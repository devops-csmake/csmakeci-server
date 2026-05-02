"""SQLite database layer — single file, no ORM."""
from __future__ import annotations

import json
import pathlib
import sqlite3
import time
import uuid
from contextlib import contextmanager
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS workflows (
    name TEXT PRIMARY KEY,
    description TEXT DEFAULT '',
    source_path TEXT,
    source_kind TEXT DEFAULT 'local',
    created_at REAL
);

CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    workflow TEXT,
    status TEXT DEFAULT 'queued',
    started_at REAL,
    finished_at REAL,
    trigger_kind TEXT DEFAULT 'manual',
    trigger_actor TEXT DEFAULT '',
    trigger_ref TEXT DEFAULT '',
    trigger_sha TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS run_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    name TEXT,
    status TEXT DEFAULT 'pending',
    started_at REAL,
    finished_at REAL,
    indent INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS run_log_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    seq INTEGER,
    stream TEXT DEFAULT 'stdout',
    ts REAL,
    line TEXT
);

CREATE TABLE IF NOT EXISTS phase_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    phase TEXT,
    key TEXT,
    value_json TEXT,
    writer TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    path TEXT,
    size INTEGER DEFAULT 0,
    sha256 TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS env_vars (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    value TEXT,
    scope_kind TEXT DEFAULT 'org',
    scope_id TEXT DEFAULT '',
    UNIQUE(name, scope_kind, scope_id)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL,
    actor TEXT DEFAULT 'system',
    action TEXT,
    target TEXT DEFAULT '',
    payload_json TEXT DEFAULT '{}'
);
"""

_db_path: pathlib.Path | None = None


def init(data_dir: pathlib.Path):
    global _db_path
    data_dir.mkdir(parents=True, exist_ok=True)
    _db_path = data_dir / "csmakeci.db"
    with connect() as conn:
        conn.executescript(SCHEMA)


@contextmanager
def connect():
    assert _db_path is not None, "db.init() must be called first"
    conn = sqlite3.connect(str(_db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Workflows
# ---------------------------------------------------------------------------

def upsert_workflow(name: str, description: str, source_path: str,
                    source_kind: str = "local"):
    with connect() as conn:
        conn.execute(
            """INSERT INTO workflows (name, description, source_path, source_kind, created_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(name) DO UPDATE SET
                 description=excluded.description,
                 source_path=excluded.source_path,
                 source_kind=excluded.source_kind""",
            (name, description, source_path, source_kind, time.time()),
        )


def list_workflows() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM workflows ORDER BY name").fetchall()
    return [dict(r) for r in rows]


def get_workflow(name: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM workflows WHERE name=?", (name,)).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

def create_run(workflow: str, trigger_kind: str = "manual",
               trigger_actor: str = "system", trigger_ref: str = "",
               trigger_sha: str = "") -> str:
    run_id = "r-" + uuid.uuid4().hex[:8]
    with connect() as conn:
        conn.execute(
            """INSERT INTO runs (id, workflow, status, started_at,
                                 trigger_kind, trigger_actor, trigger_ref, trigger_sha)
               VALUES (?, ?, 'queued', ?, ?, ?, ?, ?)""",
            (run_id, workflow, time.time(), trigger_kind, trigger_actor, trigger_ref, trigger_sha),
        )
    return run_id


def update_run_status(run_id: str, status: str):
    with connect() as conn:
        if status in ("passed", "failed", "cancelled"):
            conn.execute(
                "UPDATE runs SET status=?, finished_at=? WHERE id=?",
                (status, time.time(), run_id),
            )
        else:
            conn.execute("UPDATE runs SET status=? WHERE id=?", (status, run_id))


def get_run(run_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    return dict(row) if row else None


def list_runs(workflow: str | None = None, limit: int = 50) -> list[dict]:
    with connect() as conn:
        if workflow:
            rows = conn.execute(
                "SELECT * FROM runs WHERE workflow=? ORDER BY started_at DESC LIMIT ?",
                (workflow, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)
            ).fetchall()
    return [dict(r) for r in rows]


def sparkline_statuses(workflow: str, n: int = 20) -> list[str]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT status FROM runs WHERE workflow=? ORDER BY started_at DESC LIMIT ?",
            (workflow, n),
        ).fetchall()
    statuses = [r["status"] for r in reversed(rows)]
    while len(statuses) < n:
        statuses.insert(0, "none")
    return statuses


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------

def upsert_run_step(run_id: str, name: str, status: str = "running", indent: int = 0) -> int:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO run_steps (run_id, name, status, started_at, indent) VALUES (?, ?, ?, ?, ?)",
            (run_id, name, status, time.time(), indent),
        )
        return cur.lastrowid


def update_step_status(step_id: int, status: str):
    with connect() as conn:
        conn.execute(
            "UPDATE run_steps SET status=?, finished_at=? WHERE id=?",
            (status, time.time(), step_id),
        )


def get_run_steps(run_id: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM run_steps WHERE run_id=? ORDER BY id", (run_id,)
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Log lines
# ---------------------------------------------------------------------------

def append_log(run_id: str, seq: int, line: str, stream: str = "stdout"):
    with connect() as conn:
        conn.execute(
            "INSERT INTO run_log_lines (run_id, seq, stream, ts, line) VALUES (?, ?, ?, ?, ?)",
            (run_id, seq, stream, time.time(), line),
        )


def get_log_lines(run_id: str, after_seq: int = -1) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM run_log_lines WHERE run_id=? AND seq > ? ORDER BY seq",
            (run_id, after_seq),
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Phase memory / artifacts
# ---------------------------------------------------------------------------

def set_phase_memory(run_id: str, phase: str, key: str, value: Any, writer: str = ""):
    with connect() as conn:
        conn.execute(
            "INSERT INTO phase_memory (run_id, phase, key, value_json, writer) VALUES (?, ?, ?, ?, ?)",
            (run_id, phase, key, json.dumps(value), writer),
        )


def get_phase_memory(run_id: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM phase_memory WHERE run_id=? ORDER BY id", (run_id,)
        ).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        try:
            d["value"] = json.loads(d["value_json"])
        except Exception:
            d["value"] = d.get("value_json", "")
        result.append(d)
    return result


def add_artifact(run_id: str, path: str, size: int = 0, sha256: str = ""):
    with connect() as conn:
        conn.execute(
            "INSERT INTO artifacts (run_id, path, size, sha256) VALUES (?, ?, ?, ?)",
            (run_id, path, size, sha256),
        )


# ---------------------------------------------------------------------------
# Environment variables
# ---------------------------------------------------------------------------

def upsert_env_var(name: str, value: str, scope_kind: str = "org", scope_id: str = ""):
    with connect() as conn:
        conn.execute(
            """INSERT INTO env_vars (name, value, scope_kind, scope_id) VALUES (?, ?, ?, ?)
               ON CONFLICT(name, scope_kind, scope_id) DO UPDATE SET value=excluded.value""",
            (name, value, scope_kind, scope_id),
        )


def list_env_vars() -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM env_vars ORDER BY scope_kind, name"
        ).fetchall()
    return [dict(r) for r in rows]


def delete_env_var(var_id: int):
    with connect() as conn:
        conn.execute("DELETE FROM env_vars WHERE id=?", (var_id,))


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------

def get_stats() -> dict:
    now = time.time()
    day_ago = now - 86400
    with connect() as conn:
        active = conn.execute(
            "SELECT COUNT(*) FROM runs WHERE status='running'"
        ).fetchone()[0]
        queued = conn.execute(
            "SELECT COUNT(*) FROM runs WHERE status='queued'"
        ).fetchone()[0]
        total_24h = conn.execute(
            "SELECT COUNT(*) FROM runs WHERE started_at > ?", (day_ago,)
        ).fetchone()[0]
        passed_24h = conn.execute(
            "SELECT COUNT(*) FROM runs WHERE started_at > ? AND status='passed'", (day_ago,)
        ).fetchone()[0]
        avg_dur_row = conn.execute(
            """SELECT AVG(finished_at - started_at) FROM runs
               WHERE status='passed' AND finished_at IS NOT NULL AND started_at > ?""",
            (day_ago,),
        ).fetchone()
    pass_rate = round(passed_24h / total_24h * 100) if total_24h > 0 else 0
    avg_dur = avg_dur_row[0] or 0
    return {
        "active_runs": active,
        "queued": queued,
        "runs_24h": total_24h,
        "pass_rate": f"{pass_rate}%",
        "avg_duration": _fmt_duration(avg_dur),
    }


def _fmt_duration(seconds: float) -> str:
    if seconds <= 0:
        return "—"
    m = int(seconds // 60)
    s = int(seconds % 60)
    return f"{m}m {s:02d}s"
