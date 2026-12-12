"""One monitoring run: fetch services -> HTTP-check unique links -> qwen4-12 review of pages
that answered -> update statuses -> write notifications for institutions whose links broke
(or got fixed)."""
import asyncio
import hashlib
import json
import logging
import os
from collections import defaultdict

import httpx

from . import ai, checker, db, scraper

log = logging.getLogger("monitor")
HTTP_CONCURRENCY = int(os.environ.get("HTTP_CONCURRENCY", "6"))
MAX_SERVICES = int(os.environ.get("MAX_SERVICES", "0"))  # 0 = all; handy for quick local tests

_running = asyncio.Lock()


def is_running() -> bool:
    return _running.locked()


async def safe_check(u: str) -> dict:
    """check_url with a hard ceiling, so one stuck server can never hang a run."""
    try:
        return await asyncio.wait_for(checker.check_url(u), timeout=75)
    except asyncio.TimeoutError:
        return {"http_code": None, "final_url": None, "redirects": 0, "elapsed_ms": None,
                "error": "check timeout", "verdict": "broken", "reason": "Серверот не одговара (истек на време)",
                "method": "http", "needs_ai": False, "title": "", "text": ""}


def _upd(run_id, **kw):
    if "phase" in kw:
        log.info("run %s: %s", run_id, kw["phase"])
    sets = ", ".join(f"{k}=?" for k in kw)
    with db.tx() as c:
        c.execute(f"UPDATE runs SET {sets} WHERE id=?", (*kw.values(), run_id))


async def run_once() -> int | None:
    if _running.locked():
        return None
    async with _running:
        with db.tx() as c:
            run_id = c.execute("INSERT INTO runs(started_at,status,phase) VALUES(?,?,?)",
                               (db.now(), "running", "Преземање на листата на е-услуги")).lastrowid
        try:
            await _run(run_id)
            _upd(run_id, status="done", phase="Завршено", finished_at=db.now())
            r = db.q1("SELECT working, broken FROM runs WHERE id=?", (run_id,))
            log.info("run %s finished: %s working, %s broken", run_id, r["working"], r["broken"])
        except Exception as e:  # noqa: BLE001
            log.exception("run failed")
            _upd(run_id, status="failed", phase="Грешка", error=str(e)[:500], finished_at=db.now())
        return run_id


async def _run(run_id: int):
    async with httpx.AsyncClient() as c:
        services = await scraper.fetch_services(c)
    scraper.save_services(services)
    services = [s for s in services if s["link"]]
    if MAX_SERVICES:
        services = services[:MAX_SERVICES]

    by_url: dict[str, list[dict]] = defaultdict(list)
    for s in services:
        by_url[s["link"]].append(s)
    urls = list(by_url)
    _upd(run_id, phase="Проверка на линковите (HTTP)", total=len(urls), done=0)

    # 1) HTTP checks, a few at a time (polite to the institutions' servers)
    sem = asyncio.Semaphore(HTTP_CONCURRENCY)
    results: dict[str, dict] = {}
    done = 0

    async def one(u):
        nonlocal done
        async with sem:
            results[u] = await safe_check(u)
        done += 1
        if done % 5 == 0 or done == len(urls):
            _upd(run_id, done=done)

    await asyncio.gather(*(one(u) for u in urls))

    # 1b) confirm failures: recheck each broken link once, one at a time, after a pause,
    # so a momentary hiccup doesn't trigger a notification to an institution
    failed = [u for u, r in results.items() if r["verdict"] == "broken"]
    if failed:
        _upd(run_id, phase="Повторна проверка на неисправните линкови", total=len(failed), done=0)
        for i, u in enumerate(failed, 1):
            await asyncio.sleep(2)
            again = await safe_check(u)
            if again["verdict"] != "broken" or again.get("needs_ai"):
                again["reason"] = (again.get("reason") or "")
                again["flaky"] = True
                results[u] = again
            _upd(run_id, done=i)

    # 2) qwen4-12 reviews every page that loaded (catches "soft" errors), one request at a time
    candidates = [u for u, r in results.items() if r.get("needs_ai")]
    if ai.enabled() and candidates:
        _upd(run_id, phase="AI проверка на содржината (qwen4-12)", total=len(candidates), done=0)
        for i, u in enumerate(candidates, 1):
            r = results[u]
            key = hashlib.sha1(f"{r['final_url']}|{r['title']}|{r['text'][:1800]}".encode()).hexdigest()
            cached = db.q1("SELECT verdict, reason FROM ai_cache WHERE key=?", (key,))
            try:
                if cached:
                    v = cached
                else:
                    v = await ai.classify_page(by_url[u][0]["name"], u, r["final_url"], r["http_code"],
                                               r["title"], r["text"])
                    with db.tx() as c:
                        c.execute("INSERT OR REPLACE INTO ai_cache VALUES(?,?,?,?)",
                                  (key, v["verdict"], v["reason"], db.now()))
                r.update(verdict=v["verdict"], reason=r.get("ssl_note", "") + v["reason"], method="ai")
            except Exception as e:  # noqa: BLE001 - keep heuristic verdict
                log.warning("AI classify failed for %s: %s", u, e)
            _upd(run_id, done=i)

    # 3) persist checks + statuses, collect transitions
    ts = db.now()
    newly_broken: dict[int, list] = defaultdict(list)
    resolved: dict[int, list] = defaultdict(list)
    inst_names = {}
    working = broken = 0
    with db.tx() as c:
        for u, r in results.items():
            cid = c.execute(
                """INSERT INTO url_checks(run_id,url,checked_at,http_code,final_url,redirects,elapsed_ms,
                   error,verdict,reason,method) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (run_id, u, ts, r["http_code"], r["final_url"], r["redirects"], r["elapsed_ms"],
                 r["error"], r["verdict"], r["reason"], r["method"])).lastrowid
            for s in by_url[u]:
                prev = c.execute("SELECT status, since FROM service_status WHERE service_id=?",
                                 (s["id"],)).fetchone()
                status = r["verdict"]
                if status == "working":
                    working += 1
                else:
                    broken += 1
                if prev is None or prev["status"] != status:
                    c.execute("""INSERT OR REPLACE INTO service_status(service_id,status,since,last_checked,
                                 url_check_id,notified) VALUES(?,?,?,?,?,0)""", (s["id"], status, ts, ts, cid))
                    c.execute("""INSERT INTO status_events(service_id,run_id,at,old_status,new_status,reason)
                                 VALUES(?,?,?,?,?,?)""",
                              (s["id"], run_id, ts, prev["status"] if prev else None, status, r["reason"]))
                    item = {"id": s["id"], "name": s["name"], "link": u, "problem": r["reason"], "since": ts}
                    inst_names[s["institution_id"]] = s["institution"]
                    if status == "broken":
                        newly_broken[s["institution_id"]].append(item)
                    elif prev is not None:
                        resolved[s["institution_id"]].append(item)
                else:
                    c.execute("UPDATE service_status SET last_checked=?, url_check_id=? WHERE service_id=?",
                              (ts, cid, s["id"]))
    _upd(run_id, working=working, broken=broken)

    # 4) notifications, one per institution per run
    jobs = [(iid, items, "broken") for iid, items in newly_broken.items()] + \
           [(iid, items, "resolved") for iid, items in resolved.items()]
    if jobs:
        _upd(run_id, phase="Пишување известувања до институциите (qwen4-12)", total=len(jobs), done=0)
    for i, (iid, items, kind) in enumerate(jobs, 1):
        await _notify(run_id, iid, inst_names[iid], items, kind)
        _upd(run_id, done=i)


def _template(institution: str, items: list[dict], kind: str) -> dict:
    if kind == "broken":
        subject = f"Неисправни линкови за аплицирање на uslugi.gov.mk ({len(items)})"
        intro = ("Почитувани,\n\nПри автоматската проверка на Националниот портал за е-услуги "
                 "утврдивме дека следниве линкови „Аплицирај“ за кои е одговорна вашата институција не работат:\n")
        outro = "\nВе молиме проверете ги и поправете ги линковите што е можно побрзо.\n\nСо почит,\nТим за мониторинг на е-услуги"
    else:
        subject = f"Решено: линковите за аплицирање повторно работат ({len(items)})"
        intro = "Почитувани,\n\nВе известуваме дека следниве линкови повторно работат:\n"
        outro = "\nВи благодариме.\n\nСо почит,\nТим за мониторинг на е-услуги"
    lines = [f"\n• {it['name']}\n  {it['link']}\n  {it['problem']}" for it in items]
    return {"subject": subject, "body": intro + "".join(lines) + "\n" + outro}


async def _notify(run_id, iid, institution, items, kind):
    gen = "template"
    msg = None
    if ai.enabled():
        try:
            msg = await ai.write_notification(institution, items, kind)
            gen = "qwen4-12"
        except Exception as e:  # noqa: BLE001
            log.warning("AI notification failed for %s: %s", institution, e)
    if msg is None:
        msg = _template(institution, items, kind)
    with db.tx() as c:
        c.execute("""INSERT INTO notifications(created_at,run_id,institution_id,institution,kind,subject,body,
                     services_json,generated_by,status) VALUES(?,?,?,?,?,?,?,?,?, 'pending')""",
                  (db.now(), run_id, iid, institution, kind, msg["subject"], msg["body"],
                   json.dumps(items, ensure_ascii=False), gen))
        if kind == "broken":
            c.executemany("UPDATE service_status SET notified=1 WHERE service_id=?", [(it["id"],) for it in items])
