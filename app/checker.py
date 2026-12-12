"""HTTP check of one "Аплицирај" URL.

Rules (from the team brief): a redirect counts as working; a link is broken only when it
takes you nowhere (timeout, DNS, connection refused) or ends on an error. Pages that answer
200 are then judged by qwen4-12 (soft errors: "not found" pages served with 200, default
server pages, parked domains, empty pages).
"""
import html
import re
import ssl
import time
from urllib.parse import urlparse

import httpx

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36 UslugiLinkMonitor/1.0")
TIMEOUT = httpx.Timeout(20.0, connect=12.0)
LOGIN_HOSTS = ("eid.mk",)  # national eID login = the portal's apply flow works

BROKEN_HINTS = [
    "404 not found", "page not found", "not found", "страницата не е пронајдена", "не е пронајдена",
    "internal server error", "server error", "service unavailable", "bad gateway", "gateway timeout",
    "iis windows server", "welcome to nginx", "apache2 ubuntu default page", "it works!",
    "under construction", "во изработка", "under maintenance", "domain is for sale",
    "this domain", "account suspended", "runtime error", "an error occurred", "грешка",
]


def page_text(raw: str) -> tuple[str, str]:
    m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.S | re.I)
    title = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip() if m else ""
    body = re.sub(r"<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
    body = re.sub(r"<[^>]+>", " ", body)
    body = html.unescape(re.sub(r"\s+", " ", body)).strip()
    return title[:200], body[:4000]


def heuristic(code: int, title: str, text: str) -> dict:
    hay = f"{title} {text[:600]}".lower()
    for h in BROKEN_HINTS:
        if h in hay:
            return {"verdict": "broken", "reason": f"Страницата содржи знак за грешка: „{h}“"}
    if len(text) < 40 and not title:
        return {"verdict": "broken", "reason": "Празна страница без содржина"}
    return {"verdict": "working", "reason": f"Страницата се вчитува (HTTP {code})"}


def _err_reason(e: Exception) -> str:
    s = str(e) or e.__class__.__name__
    if isinstance(e, httpx.TimeoutException):
        return "Серверот не одговара (истек на време)"
    if "Name or service not known" in s or "getaddrinfo" in s or "nodename nor servname" in s:
        return "Доменот не постои (DNS грешка)"
    if "Connection refused" in s or "actively refused" in s:
        return "Серверот ја одбива врската"
    if isinstance(e, httpx.TooManyRedirects):
        return "Бесконечно пренасочување"
    if isinstance(e, httpx.ConnectError):
        return f"Нема врска со серверот ({s[:80]})"
    return f"Грешка при поврзување: {s[:100]}"


async def fetch(url: str, verify=True) -> dict:
    t0 = time.monotonic()
    async with httpx.AsyncClient(follow_redirects=True, timeout=TIMEOUT, verify=verify,
                                 headers={"User-Agent": UA, "Accept-Language": "mk,en;q=0.8"},
                                 max_redirects=10) as c:
        r = await c.get(url)
        raw = r.text[:400_000] if "html" in r.headers.get("content-type", "html") else ""
    return {"http_code": r.status_code, "final_url": str(r.url), "redirects": len(r.history),
            "elapsed_ms": int((time.monotonic() - t0) * 1000), "raw": raw}


async def check_url(url: str) -> dict:
    """Returns dict(http_code, final_url, redirects, elapsed_ms, error, verdict, reason, method,
    needs_ai, title, text)."""
    res = {"http_code": None, "final_url": None, "redirects": 0, "elapsed_ms": None, "error": None,
           "verdict": None, "reason": None, "method": "http", "needs_ai": False, "title": "", "text": ""}
    if not url:
        res.update(verdict="broken", reason="Нема линк за аплицирање", error="empty link")
        return res
    ssl_note = ""
    last_err = None
    for attempt in range(2):
        try:
            f = await fetch(url)
            break
        except (httpx.ConnectError, ssl.SSLError) as e:
            if "CERTIFICATE" in str(e).upper() or "SSL" in str(e).upper():
                if "expired" in str(e).lower():
                    res.update(verdict="broken", reason="SSL сертификатот е истечен", error=str(e)[:300])
                    return res
                try:  # chain issues browsers often tolerate: re-check without verification
                    f = await fetch(url, verify=False)
                    ssl_note = "Предупредување: проблем со SSL сертификат. "
                    break
                except Exception as e2:  # noqa: BLE001
                    last_err = e2
            else:
                last_err = e
        except Exception as e:  # noqa: BLE001
            last_err = e
        f = None
    if f is None:
        res.update(verdict="broken", reason=_err_reason(last_err), error=str(last_err)[:300] or repr(last_err))
        return res

    title, text = page_text(f.pop("raw"))
    res.update(f, title=title, text=text)
    code = f["http_code"]
    host = urlparse(f["final_url"]).hostname or ""
    if code >= 400:
        res.update(verdict="broken", reason=f"{ssl_note}Серверот враќа грешка HTTP {code}")
        return res
    if any(host == h or host.endswith("." + h) for h in LOGIN_HOSTS):
        res.update(verdict="working", reason="Пренасочува кон најава со eID", method="eid-login")
        return res
    h = heuristic(code, title, text)
    res.update(verdict=h["verdict"], reason=ssl_note + h["reason"], method="heuristic", needs_ai=True)
    res["ssl_note"] = ssl_note
    return res
