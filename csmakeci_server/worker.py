"""In-process run worker.

Executes workflow jobs by shelling out to csmake (or simulating runs when
csmake is not in PATH). Uses a thread pool so the Flask server stays
responsive.
"""
from __future__ import annotations

import os
import pathlib
import queue
import shutil
import subprocess
import threading
import time
from typing import Any

from csmakeci_server import db, parser

_run_queue: queue.Queue = queue.Queue()
_active_procs: dict[str, subprocess.Popen] = {}
_lock = threading.Lock()
_started = False


def start_workers(n: int = 2):
    global _started
    if _started:
        return
    _started = True
    for _ in range(n):
        t = threading.Thread(target=_worker_loop, daemon=True)
        t.start()


def enqueue(run_id: str, workflow_name: str, workflow_path: str,
            csmake_command: str = "", phases: str = ""):
    _run_queue.put({
        "run_id": run_id,
        "workflow": workflow_name,
        "workflow_path": workflow_path,
        "csmake_command": csmake_command,
        "phases": phases,
    })


def cancel(run_id: str):
    with _lock:
        proc = _active_procs.get(run_id)
    if proc:
        try:
            proc.terminate()
        except Exception:
            pass
    db.update_run_status(run_id, "cancelled")


def _worker_loop():
    while True:
        try:
            job = _run_queue.get(timeout=1)
        except queue.Empty:
            continue
        try:
            _execute_run(job)
        except Exception as e:
            try:
                _log(job["run_id"], 0, f"Worker error: {e}", "meta")
                db.update_run_status(job["run_id"], "failed")
            except Exception:
                pass
        finally:
            _run_queue.task_done()


def _execute_run(job: dict[str, Any]):
    run_id = job["run_id"]
    db.update_run_status(run_id, "running")
    _log(run_id, 0, f"Begin run {run_id}  workflow={job['workflow']}", "meta")

    csmakefile = pathlib.Path(job["workflow_path"])
    if not csmakefile.exists():
        _log(run_id, 1, f"csmakefile not found: {csmakefile}", "meta")
        db.update_run_status(run_id, "failed")
        return

    csmake_bin = _find_csmake()

    if not csmake_bin:
        _log(run_id, 1, "csmake not found in PATH — simulating run", "meta")
        _simulate_run(run_id, job)
        return

    cmd = [csmake_bin, "--csmakefile", str(csmakefile)]
    if job.get("phases"):
        cmd += ["--phases", job["phases"]]
    if job.get("csmake_command"):
        cmd.append(job["csmake_command"])

    env = {**os.environ, "CSMAKECI_RUN_ID": run_id, "CSMAKECI_WORKFLOW": job["workflow"]}

    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=env, cwd=str(csmakefile.parent),
            bufsize=1,
        )
    except Exception as e:
        _log(run_id, 2, f"Failed to start csmake: {e}", "meta")
        db.update_run_status(run_id, "failed")
        return

    with _lock:
        _active_procs[run_id] = proc

    seq_counter = [3]

    def tail(stream, stream_name):
        for line in stream:
            db.append_log(run_id, seq_counter[0], line.rstrip(), stream_name)
            seq_counter[0] += 1

    threads = [
        threading.Thread(target=tail, args=(proc.stdout, "stdout"), daemon=True),
        threading.Thread(target=tail, args=(proc.stderr, "stderr"), daemon=True),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    proc.wait()
    with _lock:
        _active_procs.pop(run_id, None)

    status = "passed" if proc.returncode == 0 else "failed"
    _log(run_id, seq_counter[0], f"Run {run_id} finished — {status}", "meta")
    db.update_run_status(run_id, status)


def _simulate_run(run_id: str, job: dict):
    """Synthesize log output when csmake is unavailable (demo / dev mode)."""
    sections = parser.parse_csmake(job["workflow_path"])
    jobs = [s for s in sections if s["type"] == "Job"]
    if not jobs:
        jobs = [{"type": "Job", "id": "default", "options": {}}]

    seq = 1
    lines = [
        f"BEGINNING PHASE: build",
        f"+ command@  Begin",
    ]
    for j in jobs:
        jid = j["id"]
        cmd_name = j["options"].get("csmake-command", "(default)")
        lines += [
            f"++ Job@{jid}  Begin",
            f"   csmake-command={cmd_name}",
        ]
        time.sleep(0.1)
        lines.append(f"++ Job@{jid}  Passed")
        db.upsert_run_step(run_id, f"Job@{jid}", "passed", indent=1)

    lines += [
        "+ command@  Passed",
        "ENDING PHASE: build",
        "",
        f"Run {run_id} — PASSED",
    ]
    for line in lines:
        db.append_log(run_id, seq, line, "stdout")
        seq += 1
        time.sleep(0.03)

    db.update_run_status(run_id, "passed")


def _find_csmake() -> str | None:
    # 1. PATH
    found = shutil.which("csmake")
    if found:
        return found
    # 2. sibling csmakeci directory (common dev layout)
    candidate = pathlib.Path(__file__).parent.parent.parent / "csmakeci" / "csmakeci"
    if candidate.exists():
        return str(candidate)
    return None


def _log(run_id: str, seq: int, line: str, stream: str = "stdout"):
    try:
        db.append_log(run_id, seq, line, stream)
    except Exception:
        pass
