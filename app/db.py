"""SQLite storage. One file under DATA_DIR (bind-mounted from ./.stack-data on RepoRun)."""
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

DATA_DIR = os.environ.get("DATA_DIR", "./data")
DB_PATH = os.path.join(DATA_DIR, "monitor.db")
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS services (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    institution_id INTEGER,
    institution TEXT,
    link TEXT,
    app_type INTEGER,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT, finished_at TEXT,
    status TEXT,            -- running | done | failed
    phase TEXT,
    total INTEGER DEFAULT 0, done INTEGER DEFAULT 0,
    working INTEGER DEFAULT 0, broken INTEGER DEFAULT 0,
    error TEXT
);
CREATE TABLE IF NOT EXISTS url_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER, url TEXT, checked_at TEXT,
    http_code INTEGER, final_url TEXT, redirects INTEGER,
    elapsed_ms INTEGER, error TEXT,
    verdict TEXT,           -- working | broken
    reason TEXT,
    method TEXT             -- http | eid-login | ai | heuristic
);
CREATE INDEX IF NOT EXISTS ix_url_checks_run ON url_checks(run_id, url);
CREATE TABLE IF NOT EXISTS service_status (
    service_id INTEGER PRIMARY KEY,
    status TEXT, since TEXT, last_checked TEXT,
    url_check_id INTEGER, notified INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS status_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    service_id INTEGER, run_id INTEGER, at TEXT,
    old_status TEXT, new_status TEXT, reason TEXT
);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT, run_id INTEGER,
    institution_id INTEGER, institution TEXT,
    kind TEXT,              -- broken | resolved
    subject TEXT, body TEXT, services_json TEXT,
    generated_by TEXT,      -- qwen | template
    status TEXT DEFAULT 'pending'   -- pending | sent
);
CREATE TABLE IF NOT EXISTS ai_cache (
    key TEXT PRIMARY KEY, verdict TEXT, reason TEXT, created_at TEXT
);
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect() -> sqlite3.Connection:
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


_conn = None


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = connect()
        _conn.executescript(SCHEMA)
    return _conn


@contextmanager
def tx():
    with _lock:
        c = conn()
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise


def q(sql, args=()):
    with _lock:
        return [dict(r) for r in conn().execute(sql, args).fetchall()]


def q1(sql, args=()):
    rows = q(sql, args)
    return rows[0] if rows else None
