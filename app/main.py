import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import ai, db, monitor

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

INTERVAL_MIN = int(os.environ.get("CHECK_INTERVAL_MIN", "360"))
HERE = os.path.dirname(__file__)


async def scheduler():
    await asyncio.sleep(5)
    while True:
        last = db.q1("SELECT started_at FROM runs WHERE status='done' ORDER BY id DESC LIMIT 1")
        due = True
        if last:
            from datetime import datetime, timezone
            age = (datetime.now(timezone.utc) - datetime.strptime(last["started_at"], "%Y-%m-%dT%H:%M:%SZ")
                   .replace(tzinfo=timezone.utc)).total_seconds() / 60
            due = age >= INTERVAL_MIN
        if due:
            await monitor.run_once()
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app):
    db.conn()
    # a run interrupted by a restart is marked failed
    with db.tx() as c:
        c.execute("UPDATE runs SET status='failed', phase='Прекинато', finished_at=? WHERE status='running'",
                  (db.now(),))
    task = asyncio.create_task(scheduler())
    yield
    task.cancel()


app = FastAPI(title="Монитор на е-услуги", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")
tpl = Jinja2Templates(directory=os.path.join(HERE, "templates"))


def fmt_ts(ts):
    if not ts:
        return "—"
    return ts.replace("T", " ").replace("Z", " UTC")


tpl.env.filters["ts"] = fmt_ts

SERVICE_ROWS = """
SELECT s.id, s.name, s.institution_id, s.institution, s.link, s.app_type,
       st.status, st.since, st.last_checked, st.notified,
       uc.http_code, uc.final_url, uc.redirects, uc.elapsed_ms, uc.reason, uc.method
FROM services s
JOIN service_status st ON st.service_id = s.id
LEFT JOIN url_checks uc ON uc.id = st.url_check_id
"""


def summary():
    total = db.q1("SELECT COUNT(*) n FROM service_status")["n"]
    broken = db.q1("SELECT COUNT(*) n FROM service_status WHERE status='broken'")["n"]
    insts = db.q1("""SELECT COUNT(DISTINCT s.institution_id) n FROM service_status st
                     JOIN services s ON s.id=st.service_id WHERE st.status='broken'""")["n"]
    pending = db.q1("SELECT COUNT(*) n FROM notifications WHERE status='pending'")["n"]
    run = db.q1("SELECT * FROM runs ORDER BY id DESC LIMIT 1")
    last_done = db.q1("SELECT * FROM runs WHERE status='done' ORDER BY id DESC LIMIT 1")
    return {"total": total, "broken": broken, "working": total - broken, "institutions_affected": insts,
            "pending_notifications": pending, "run": run, "last_done": last_done,
            "running": monitor.is_running(), "ai": ai.enabled(), "model": ai.MODEL,
            "uptime_pct": round(100 * (total - broken) / total, 1) if total else None}


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    broken = db.q(SERVICE_ROWS + " WHERE st.status='broken' ORDER BY s.institution, s.name")
    groups = {}
    for r in broken:
        groups.setdefault((r["institution_id"], r["institution"]), []).append(r)
    institutions = db.q("""
        SELECT s.institution_id id, s.institution name, COUNT(*) total,
               SUM(st.status='broken') broken
        FROM services s JOIN service_status st ON st.service_id=s.id
        GROUP BY s.institution_id ORDER BY broken DESC, total DESC""")
    runs = db.q("SELECT * FROM runs ORDER BY id DESC LIMIT 8")
    events = db.q("""SELECT e.*, s.name, s.institution FROM status_events e JOIN services s ON s.id=e.service_id
                     WHERE e.old_status IS NOT NULL ORDER BY e.id DESC LIMIT 15""")
    return tpl.TemplateResponse(request, "dashboard.html", {
        "s": summary(), "groups": groups, "institutions": institutions, "runs": runs, "events": events,
        "nav": "dash"})


@app.get("/services", response_class=HTMLResponse)
def services(request: Request, status: str = "", q: str = "", institution: int | None = None, page: int = 1):
    sql, args = SERVICE_ROWS + " WHERE 1=1", []
    if status in ("working", "broken"):
        sql += " AND st.status=?"
        args.append(status)
    if institution:
        sql += " AND s.institution_id=?"
        args.append(institution)
    rows = db.q(sql + " ORDER BY st.status='working', s.institution, s.name", args)
    if q:
        ql = q.lower()
        rows = [r for r in rows if ql in (r["name"] or "").lower() or ql in (r["institution"] or "").lower()
                or ql in (r["link"] or "").lower()]
    inst = db.q1("SELECT institution FROM services WHERE institution_id=? LIMIT 1", (institution,)) if institution else None
    per = 15
    total = len(rows)
    pages = max(1, -(-total // per))
    page = min(max(1, page), pages)
    return tpl.TemplateResponse(request, "services.html", {
        "s": summary(), "rows": rows[(page - 1) * per: page * per], "total": total, "pages": pages, "page": page,
        "status": status, "q": q, "institution": institution,
        "inst_name": inst["institution"] if inst else None, "nav": "services"})


@app.get("/institutions", response_class=HTMLResponse)
def institutions_page(request: Request):
    rows = db.q("""
        SELECT s.institution_id id, s.institution name, COUNT(*) total, SUM(st.status='broken') broken,
               (SELECT COUNT(*) FROM notifications n WHERE n.institution_id=s.institution_id AND n.status='pending') pending
        FROM services s JOIN service_status st ON st.service_id=s.id
        GROUP BY s.institution_id ORDER BY broken DESC, total DESC""")
    return tpl.TemplateResponse(request, "institutions.html", {"s": summary(), "institutions": rows, "nav": "institutions"})


@app.get("/outbox", response_class=HTMLResponse)
def outbox(request: Request):
    notes = db.q("SELECT * FROM notifications ORDER BY id DESC LIMIT 200")
    for n in notes:
        n["services"] = json.loads(n["services_json"] or "[]")
    return tpl.TemplateResponse(request, "outbox.html", {"s": summary(), "notes": notes, "nav": "outbox"})


@app.post("/outbox/{nid}/sent")
def mark_sent(nid: int):
    with db.tx() as c:
        c.execute("UPDATE notifications SET status='sent' WHERE id=?", (nid,))
    return RedirectResponse("/outbox", status_code=303)


@app.post("/api/run")
async def trigger_run():
    if monitor.is_running():
        return JSONResponse({"started": False, "reason": "already running"}, status_code=409)
    asyncio.create_task(monitor.run_once())
    await asyncio.sleep(0.3)
    return {"started": True}


@app.get("/api/status")
def api_status():
    s = summary()
    return {k: v for k, v in s.items()}


@app.get("/api/services")
def api_services(status: str = ""):
    sql, args = SERVICE_ROWS, []
    if status:
        sql += " WHERE st.status=?"
        args.append(status)
    return db.q(sql, args)
