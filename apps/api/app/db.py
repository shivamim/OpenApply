"""SQLite persistence. Every private record is scoped by user_id."""
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

DB_PATH = os.getenv("OPENAPPLY_DATABASE", "data/openapply.sqlite3")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
 id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE, password TEXT NOT NULL,
 name TEXT NOT NULL, profile TEXT NOT NULL DEFAULT '{}', preferences TEXT NOT NULL DEFAULT '{}',
 resume_text TEXT NOT NULL DEFAULT '', resume_name TEXT NOT NULL DEFAULT '', resume BLOB,
 next_run INTEGER NOT NULL DEFAULT 0, last_run INTEGER NOT NULL DEFAULT 0,
 created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions(
 token_hash TEXT PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
 csrf TEXT NOT NULL, expires INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs(
 id INTEGER PRIMARY KEY, external_key TEXT NOT NULL UNIQUE, source TEXT NOT NULL,
 board TEXT NOT NULL DEFAULT '', external_id TEXT NOT NULL,
 title TEXT NOT NULL, company TEXT NOT NULL, location TEXT NOT NULL,
 remote INTEGER NOT NULL, description TEXT NOT NULL, url TEXT NOT NULL,
 published TEXT NOT NULL DEFAULT '', discovered INTEGER NOT NULL, updated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS applications(
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 job_id INTEGER NOT NULL REFERENCES jobs(id), status TEXT NOT NULL DEFAULT 'saved',
 draft TEXT NOT NULL DEFAULT '{}', notes TEXT NOT NULL DEFAULT '',
 receipt TEXT NOT NULL DEFAULT '', last_error TEXT NOT NULL DEFAULT '',
 attempt_at INTEGER NOT NULL DEFAULT 0, updated INTEGER NOT NULL,
 UNIQUE(user_id,job_id)
);
CREATE TABLE IF NOT EXISTS events(
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 kind TEXT NOT NULL, detail TEXT NOT NULL, created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_attempts(
 key TEXT PRIMARY KEY, hits INTEGER NOT NULL, expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_updated ON jobs(updated);
CREATE INDEX IF NOT EXISTS idx_apps_user ON applications(user_id,updated);
CREATE INDEX IF NOT EXISTS idx_events_user ON events(user_id,created);
"""

@contextmanager
def db():
    path = Path(DB_PATH)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA secure_delete=ON")
    con.execute("PRAGMA busy_timeout=15000")
    try:
        yield con
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()

def init():
    with db() as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(SCHEMA)
        if os.name != "nt":
            os.chmod(DB_PATH, 0o600)

def now():
    return int(time.time())

def event(con, user_id, kind, detail):
    con.execute("INSERT INTO events(user_id,kind,detail,created) VALUES(?,?,?,?)",
                (user_id,kind,str(detail)[:500],now()))
