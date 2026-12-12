"""qwen4-12 via the VEZILKA LiteLLM proxy (OpenAI-compatible).

Rules from the hackathon brief: one request in flight per model (global lock),
max_tokens >= 32768 because the model reasons before answering, retry with backoff.
"""
import asyncio
import json
import logging
import os
import re

import httpx

log = logging.getLogger("ai")

BASE_URL = os.environ.get("LITELLM_BASE_URL", "https://litellm.vezilka.ai/v1").rstrip("/")
API_KEY = os.environ.get("LITELLM_API_KEY", "")
MODEL = os.environ.get("QWEN_MODEL", "qwen4-12")

_lock = asyncio.Lock()


def enabled() -> bool:
    return bool(API_KEY)


async def chat(messages: list[dict], retries: int = 3, timeout: float = 150) -> str:
    if not enabled():
        raise RuntimeError("LITELLM_API_KEY not set")
    body = {"model": MODEL, "messages": messages, "max_tokens": 32768, "temperature": 0.2}
    headers = {"Authorization": f"Bearer {API_KEY}"}
    delay = 3.0
    async with _lock:  # one request in parallel per model
        for attempt in range(retries):
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=15)) as c:
                    r = await asyncio.wait_for(
                        c.post(f"{BASE_URL}/chat/completions", json=body, headers=headers), timeout + 20)
                if r.status_code >= 500 or r.status_code == 429:
                    raise httpx.HTTPStatusError(f"{r.status_code}", request=r.request, response=r)
                r.raise_for_status()
                content = (r.json()["choices"][0]["message"].get("content") or "").strip()
                if not content:
                    raise RuntimeError("empty content")
                return content
            except Exception as e:  # noqa: BLE001
                log.warning("LLM call failed (attempt %s): %s", attempt + 1, e)
                if attempt == retries - 1:
                    raise
                await asyncio.sleep(delay)
                delay *= 2
    raise RuntimeError("unreachable")


def _parse_json(text: str) -> dict:
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    m = re.search(r"\{.*\}", text, re.S)
    return json.loads(m.group(0) if m else text)


CLASSIFY_SYSTEM = (
    "Ти си систем за мониторинг на е-услуги на порталот uslugi.gov.mk. "
    "Добиваш резултат од отворање на линкот 'Аплицирај' за една е-услуга. "
    "Одлучи дали граѓанинот би стигнал до функционална страница за услугата.\n"
    "РАБОТИ (working): страница за најава/регистрација, почетна страница на системот на институцијата, "
    "формулар, портал за е-услуги, страница со содржина за услугата. Пренасочувањата се во ред.\n"
    "НЕ РАБОТИ (broken): страница за грешка (404, 500, 'not found', 'грешка', 'error'), "
    "стандардна страница на веб-сервер (IIS/Apache/nginx welcome), паркиран или истечен домен, "
    "'во изработка'/'under construction'/'maintenance', празна страница без содржина, "
    "страница што очигледно не е поврзана со институцијата.\n"
    "Одговори САМО со JSON: {\"verdict\": \"working\" или \"broken\", "
    "\"reason\": \"кратко објаснување на македонски (до 20 збора)\"}"
)


async def classify_page(service_hint: str, url: str, final_url: str, code: int, title: str, text: str) -> dict:
    user = (
        f"Услуга (пример): {service_hint}\n"
        f"Оригинален линк: {url}\nКрајна адреса по пренасочување: {final_url}\n"
        f"HTTP статус: {code}\nНаслов на страница: {title or '(нема)'}\n"
        f"Текст од страницата (скратен):\n{text[:1800] or '(празно)'}"
    )
    out = _parse_json(await chat([{"role": "system", "content": CLASSIFY_SYSTEM},
                                  {"role": "user", "content": user}]))
    verdict = "broken" if str(out.get("verdict", "")).lower().startswith("broken") else "working"
    return {"verdict": verdict, "reason": str(out.get("reason", ""))[:300]}


NOTIFY_SYSTEM = (
    "Пишуваш службени известувања на македонски јазик во име на тимот за мониторинг на "
    "Националниот портал за е-услуги (uslugi.gov.mk). Известувањето оди до институцијата што е "
    "одговорна за услугите. Биди учтив, конкретен и краток. За секоја услуга наведи го линкот, "
    "проблемот и препорачан чекор за поправка. Не измислувај податоци што не се дадени. "
    "Одговори САМО со JSON: {\"subject\": \"...\", \"body\": \"...\"} (body е обичен текст со нови редови)."
)


async def write_notification(institution: str, items: list[dict], kind: str = "broken") -> dict:
    lines = []
    for it in items:
        lines.append(f"- Услуга: {it['name']}\n  Линк: {it['link']}\n  Проблем: {it['problem']}"
                     f"\n  Откриено: {it['since']}")
    task = ("Следниве линкови 'Аплицирај' НЕ РАБОТАТ. Побарај итна поправка." if kind == "broken"
            else "Следниве линкови повторно работат. Извести ја институцијата дека проблемот е решен.")
    user = f"Институција: {institution}\n{task}\n\n" + "\n".join(lines)
    out = _parse_json(await chat([{"role": "system", "content": NOTIFY_SYSTEM},
                                  {"role": "user", "content": user}]))
    return {"subject": str(out["subject"]).strip(), "body": str(out["body"]).strip()}
