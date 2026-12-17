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
CREATE TABLE IF NOT EXISTS agent_tasks(
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 application_id INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
 stage TEXT NOT NULL DEFAULT 'evaluate', state TEXT NOT NULL DEFAULT 'queued',
 assessment TEXT NOT NULL DEFAULT '{}', packet TEXT NOT NULL DEFAULT '{}',
 snapshot TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
 attempts INTEGER NOT NULL DEFAULT 0, next_at INTEGER NOT NULL DEFAULT 0,
 lease_until INTEGER NOT NULL DEFAULT 0, lease_token TEXT NOT NULL DEFAULT '',
 created INTEGER NOT NULL, updated INTEGER NOT NULL,
 UNIQUE(user_id,application_id)
);
CREATE TABLE IF NOT EXISTS agent_events(
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 task_id INTEGER NOT NULL REFERENCES agent_tasks(id) ON DELETE CASCADE,
 stage TEXT NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL, created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_ai_usage(
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS intake_keys(
 user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
 token_hash TEXT NOT NULL UNIQUE, created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS response_signals(
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 application_id INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
 event_key TEXT NOT NULL, kind TEXT NOT NULL, summary TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'pending', created INTEGER NOT NULL,
 UNIQUE(user_id,event_key)
);
CREATE TABLE IF NOT EXISTS discovery_runs(
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 state TEXT NOT NULL DEFAULT 'running', started INTEGER NOT NULL, finished INTEGER NOT NULL DEFAULT 0,
 found INTEGER NOT NULL DEFAULT 0, queued INTEGER NOT NULL DEFAULT 0, submitted INTEGER NOT NULL DEFAULT 0,
 errors TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS source_cache(
 key TEXT PRIMARY KEY, provider TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '[]',
 fetched INTEGER NOT NULL DEFAULT 0, retry_at INTEGER NOT NULL DEFAULT 0,
 lease_until INTEGER NOT NULL DEFAULT 0, lease_token TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS provider_limits(
 provider TEXT PRIMARY KEY, next_at INTEGER NOT NULL DEFAULT 0, cooldown_until INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_discovery_user ON discovery_runs(user_id,started);
CREATE INDEX IF NOT EXISTS idx_response_user ON response_signals(user_id,state,created);
CREATE INDEX IF NOT EXISTS idx_agent_due ON agent_tasks(state,next_at);
CREATE INDEX IF NOT EXISTS idx_agent_user ON agent_tasks(user_id,updated);
CREATE INDEX IF NOT EXISTS idx_agent_events ON agent_events(user_id,task_id,created);
CREATE INDEX IF NOT EXISTS idx_agent_ai_usage ON agent_ai_usage(user_id,created);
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
        # Additive migration from v1; public provider jobs retain NULL owner.
        columns={r["name"] for r in con.execute("PRAGMA table_info(jobs)")}
        if "owner_id" not in columns:
            con.execute("ALTER TABLE jobs ADD COLUMN owner_id INTEGER REFERENCES users(id) ON DELETE CASCADE")
        if "canonical_key" not in columns:
            from .links import canonical_key
            con.execute("ALTER TABLE jobs ADD COLUMN canonical_key TEXT NOT NULL DEFAULT ''")
            for row in con.execute("SELECT id,url FROM jobs").fetchall():
                try:key=canonical_key(row["url"])
                except ValueError:continue
                con.execute("UPDATE jobs SET canonical_key=? WHERE id=?",(key,row["id"]))
        con.execute("CREATE INDEX IF NOT EXISTS idx_jobs_owner ON jobs(owner_id,updated)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_jobs_canonical ON jobs(canonical_key)")
        from .geography import FIELDS
        for name,(kind,default) in FIELDS.items():
            if name not in columns:
                literal="NULL" if default is None else str(default) if isinstance(default,int) else "'"+default.replace("'","''")+"'"
                con.execute(f"ALTER TABLE jobs ADD COLUMN {name} {kind} DEFAULT {literal}")
        con.execute("CREATE INDEX IF NOT EXISTS idx_jobs_market ON jobs(source,availability,updated)")
        appcols={r["name"] for r in con.execute("PRAGMA table_info(applications)")}
        if "follow_up_at" not in appcols:
            con.execute("ALTER TABLE applications ADD COLUMN follow_up_at INTEGER NOT NULL DEFAULT 0")
        if "last_contact_at" not in appcols:
            con.execute("ALTER TABLE applications ADD COLUMN last_contact_at INTEGER NOT NULL DEFAULT 0")
        con.execute("CREATE INDEX IF NOT EXISTS idx_apps_follow_up ON applications(user_id,follow_up_at)")
        # v3 removes legacy automatic submission without the agent policy.
        for row in con.execute("SELECT id,preferences FROM users WHERE json_extract(preferences,'$.mode')='auto' AND COALESCE(json_extract(preferences,'$.agentic_enabled'),0)=0").fetchall():
            con.execute("UPDATE users SET preferences=json_set(preferences,'$.mode','review') WHERE id=?",(row["id"],))
            event(con,row["id"],"settings","Legacy auto mode changed to review; enable specialist agents to opt in again")
        con.execute("""UPDATE agent_tasks SET state='skipped',stage='done',reason='Application already progressed',lease_token='',lease_until=0
            WHERE state NOT IN ('submitted','skipped','cancelled') AND application_id IN
            (SELECT id FROM applications WHERE status IN ('applied','interview','offer','rejected','withdrawn') AND receipt='')""")
        if os.name != "nt":
            os.chmod(DB_PATH, 0o600)

def now():
    return int(time.time())

def event(con, user_id, kind, detail):
    con.execute("INSERT INTO events(user_id,kind,detail,created) VALUES(?,?,?,?)",
                (user_id,kind,str(detail)[:500],now()))
