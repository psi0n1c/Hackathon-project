# Монитор на е-услуги · uslugi.gov.mk link monitor

**AJ HACK · VEZILKA Hackathon 2026 · team66 · Theme 4 (AI for Public Administration) + Theme 11 (Trustworthy AI)**

Citizens apply for e-services on [uslugi.gov.mk](https://uslugi.gov.mk/services-by-application-type.nspx?serviceApplicationTypeId=1)
by clicking **„Аплицирај“**. Many of those buttons point to institutions' own systems. When one of those
links breaks, the citizen hits a dead end, and nobody at the institution knows about it.

This PoC watches **every „Аплицирај“ link** on the portal and, when one breaks, **writes a notification to the
responsible institution** so it can fix it.

## What it does

1. **Collects the services.** It calls the portal's own JSON endpoint (`POST /Services/GetServices`) and gets all
   ~350 e-services with the institution responsible and the apply link (portal links and external links).
2. **Checks every unique link over HTTP.** Redirects count as working. A link is **broken** when it takes
   you nowhere (timeout, DNS error, refused connection, expired SSL) or ends on an HTTP error (4xx/5xx).
   Portal links that redirect to the national **eID login** count as working.
3. **Has `qwen4-12` read the pages that loaded.** A page can answer `200 OK` and still be broken: a
   "not found" page, a default IIS/nginx page, a parked domain, "under construction", an empty page.
   The LLM reads the title and text and decides working or broken, with a short reason in Macedonian.
   Verdicts are cached by page content, so unchanged pages don't cost a model call next time.
4. **Tracks status over time.** Every run is stored; a link changing from working to broken (or back) is an event.
5. **Notifies the institution.** For each institution with newly broken links, `qwen4-12` writes one formal
   message in Macedonian listing each service, its link, the problem and a suggested fix. When links are
   fixed, it writes a "resolved" message. In the PoC, messages go to the **Известувања** outbox in the
   dashboard instead of real email, so we never spam real institutions during a hackathon.
6. **Dashboard.** Working/broken totals, broken links grouped by institution, per-institution view,
   searchable list of all services, history of runs and changes, "Провери сега" button.

Checks run automatically every 6 hours (`CHECK_INTERVAL_MIN`).

## VEZILKA models used

| Model | Used for |
|---|---|
| `qwen4-12` (LiteLLM) | Judging whether a loaded page actually works (soft-error detection) and writing the notifications to institutions |

Rules from the brief are respected: one request in flight at a time (global lock), `max_tokens = 32768`,
retry with backoff, and a rule-based fallback when the model is unavailable.

**Next steps (not in the PoC):** `dots.mocr` on screenshots for JavaScript-only pages, `gliner-ner` to extract
institution contacts from service pages, `qwen3-embedding-0.6b` to group similar failures, real email or
ticket delivery, a login for each institution to see only its own services.

## Run locally

```bash
pip install -r requirements.txt
cp .env.example .env        # fill in LITELLM_API_KEY
set -a; . ./.env; set +a
uvicorn app.main:app --port 8000
# open http://localhost:8000 — the first check starts 5 seconds after launch
```

## Deploy (RepoRun)

`docker-compose.yml` + `stack.yml` at the repo root. Set `LITELLM_API_KEY` (and optionally `QWEN_MODEL`,
`CHECK_INTERVAL_MIN`) under the stack's **Environment**. Data lives in `./.stack-data` (SQLite).

## Structure

```
app/scraper.py   – service list from uslugi.gov.mk
app/checker.py   – HTTP check of one link + rule-based fallback
app/ai.py        – qwen4-12 client, page classification, notification writing
app/monitor.py   – one monitoring run: check → AI review → statuses → notifications
app/main.py      – FastAPI dashboard + scheduler + JSON API (/api/status, /api/services, POST /api/run)
```
