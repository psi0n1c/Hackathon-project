"""Fetches the list of e-services and their "Аплицирај" links from uslugi.gov.mk.

The page services-by-application-type.nspx?serviceApplicationTypeId=1 is rendered by
Angular from the JSON endpoint POST /Services/GetServices, so we call that directly.
"""
import httpx

from . import db

PORTAL = "https://uslugi.gov.mk"
UA = "Mozilla/5.0 (compatible; UslugiLinkMonitor/1.0; hackathon PoC)"


def absolute(link: str) -> str:
    link = (link or "").strip()
    if not link:
        return ""
    if link.startswith("//"):
        return "https:" + link
    if link.startswith("/"):
        return PORTAL + link
    if not link.lower().startswith(("http://", "https://")):
        return "http://" + link
    return link


async def fetch_services(client: httpx.AsyncClient) -> list[dict]:
    payload = {"searchModel": {
        "CurrentPage": 1, "MaxSize": 10, "ItemsPerPage": 1000,
        "ApplicationTypeId": 1, "SearchTerm": "",
        "CitizenCompany": {"Key": 0}, "LifeEvents": [], "EidLevels": [],
        "SubCategories": [], "Tags": [], "PortalUserType": {"Key": 0},
        "ServiceApplicationType": {"Key": 1},
    }}
    r = await client.post(f"{PORTAL}/Services/GetServices", json=payload,
                          headers={"User-Agent": UA}, timeout=60)
    r.raise_for_status()
    items = r.json().get("Items") or []
    out = []
    for it in items:
        out.append({
            "id": it["Id"],
            "name": (it.get("AdministrativeProcedureServiceName") or "").strip(),
            "institution_id": it.get("InstitutionId"),
            "institution": (it.get("OwnerName") or "").strip(),
            "link": absolute(it.get("ServiceExternalApplicationLink") or ""),
            "app_type": it.get("ServiceApplicationType"),
        })
    return out


def save_services(services: list[dict]) -> None:
    ts = db.now()
    with db.tx() as c:
        for s in services:
            c.execute(
                """INSERT INTO services(id,name,institution_id,institution,link,app_type,updated_at)
                   VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET name=excluded.name, institution_id=excluded.institution_id,
                   institution=excluded.institution, link=excluded.link, app_type=excluded.app_type,
                   updated_at=excluded.updated_at""",
                (s["id"], s["name"], s["institution_id"], s["institution"], s["link"], s["app_type"], ts))
