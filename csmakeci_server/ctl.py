"""csmakeci-serverctl — management CLI for a running csmakeci-server.

Talks to the server API over HTTP.  All commands work against a local
or remote server; point at one with --url.

Commands
--------
  autoscan <path>        Find and register all pipelines under a path
  monitor                Live top-like view of all pipelines and runs
  list                   Print all registered pipelines
  status                 Print server stats
  run <workflow>         Trigger a workflow run
  logs <run-id>          Stream or print logs for a run
"""
from __future__ import annotations

import argparse
import json
import os
import select
import sys
import time
import urllib.error
import urllib.request
from typing import Any


# ---------------------------------------------------------------------------
# ANSI helpers
# ---------------------------------------------------------------------------

_COLORS = sys.stdout.isatty()

_R  = "\033[0m"       # reset
_B  = "\033[1m"       # bold
_DIM = "\033[2m"
_GREEN  = "\033[32m"
_RED    = "\033[31m"
_YELLOW = "\033[33m"
_CYAN   = "\033[36m"
_GRAY   = "\033[90m"

def _c(code: str, text: str) -> str:
    return f"{code}{text}{_R}" if _COLORS else text

def _status_color(status: str) -> str:
    s = status.lower()
    if s in ("passed", "success"):   return _c(_GREEN,  status)
    if s in ("failed", "failure"):   return _c(_RED,    status)
    if s in ("running",):            return _c(_YELLOW, status)
    if s in ("queued", "pending"):   return _c(_CYAN,   status)
    return _c(_GRAY, status)

_SPARK_CHARS = " ▁▂▃▄▅▆▇█"

def _spark(status: str) -> str:
    if status in ("passed", "success"):  ch = "▇"
    elif status in ("failed", "failure"): ch = "▇"
    elif status == "running":             ch = "▄"
    elif status == "none":                ch = "▁"
    else:                                 ch = "▂"

    if not _COLORS:
        return ch
    if status in ("passed", "success"):   return _c(_GREEN, ch)
    if status in ("failed", "failure"):   return _c(_RED,   ch)
    if status == "running":               return _c(_YELLOW, ch)
    return _c(_GRAY, ch)


# ---------------------------------------------------------------------------
# API client (tiny, no deps)
# ---------------------------------------------------------------------------

class _API:
    def __init__(self, url: str):
        self.url = url.rstrip("/")

    def get(self, path: str, **params) -> Any:
        url = self.url + path
        if params:
            from urllib.parse import urlencode
            url += "?" + urlencode({k: v for k, v in params.items() if v is not None})
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise SystemExit(f"Server error {e.code}: {e.read().decode(errors='replace')}") from e
        except Exception as e:
            raise SystemExit(f"Cannot reach server at {self.url}: {e}") from e

    def post(self, path: str, body: dict | None = None) -> Any:
        url = self.url + path
        data = json.dumps(body or {}).encode()
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise SystemExit(f"Server error {e.code}: {e.read().decode(errors='replace')}") from e
        except Exception as e:
            raise SystemExit(f"Cannot reach server at {self.url}: {e}") from e

    def stream(self, path: str):
        """Yield raw SSE lines from a text/event-stream endpoint."""
        url = self.url + path
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=300) as r:
            for raw in r:
                yield raw.decode(errors="replace").rstrip("\n")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def _cmd_autoscan(api: _API, args):
    path = args.path
    print(f"Scanning {path} …")
    result = api.post("/api/autoscan", {"path": path})
    scan_id = result.get("scan_id")
    if not scan_id:
        raise SystemExit(f"Unexpected response: {result}")

    # Poll until the server-side scan completes.
    spinner = "|/-\\"
    i = 0
    while True:
        time.sleep(0.5)
        status = api.get(f"/api/autoscan/{scan_id}")
        if status["status"] == "running":
            print(f"\r  {spinner[i % len(spinner)]}  scanning…", end="", flush=True)
            i += 1
            continue
        print("\r" + " " * 30 + "\r", end="")  # clear spinner line
        if status["status"] == "error":
            raise SystemExit(f"Scan failed: {status.get('error')}")
        names = status.get("workflows", [])
        found = len(names)
        if found == 0:
            print("No pipelines found.")
        else:
            print(f"Found {found} pipeline{'s' if found != 1 else ''}:")
            for name in names:
                print(f"  {_c(_GREEN, '✓')}  {name}")
        return


def _cmd_list(api: _API, args):
    data = api.get("/api/workflows")
    workflows = data.get("workflows", [])
    if not workflows:
        print("No pipelines registered.  Try: csmakeci-serverctl autoscan <path>")
        return

    w = max(len(wf["name"]) for wf in workflows)
    print(f"  {'PIPELINE':<{w}}  {'LAST STATUS':<12}  {'LAST RUN':<10}  AGE")
    print(f"  {'─'*w}  {'─'*12}  {'─'*10}  {'─'*12}")
    for wf in workflows:
        last = wf.get("last_run") or {}
        status = last.get("status", "—")
        run_id = (last.get("id") or "—")[:10]
        age = _rel(last.get("started_at"))
        sparkline = "".join(_spark(s) for s in (wf.get("sparkline") or [])[-16:])
        print(f"  {wf['name']:<{w}}  {_status_color(status):<12}  {run_id:<10}  {_c(_GRAY, age):<12}  {sparkline}")
        src = wf.get("source_path", "")
        if src:
            print(f"  {_c(_GRAY, os.path.dirname(src))}")


def _cmd_status(api: _API, args):
    data = api.get("/api/status")
    stats = data.get("stats", {})
    print(f"  {_c(_B, 'csmakeci-server')}  {_c(_GRAY, data.get('version','?'))}")
    print(f"  Server       {api.url}")
    print(f"  Workflows    {data.get('workflow_count', 0)}")
    print(f"  Active runs  {stats.get('active_runs', 0)}")
    print(f"  Queued       {stats.get('queued', 0)}")
    print(f"  Pass rate    {stats.get('pass_rate', '—')}  (24 h)")
    print(f"  Avg duration {stats.get('avg_duration', '—')}  (24 h)")
    active = data.get("active_runs", [])
    if active:
        print()
        print("  Active:")
        for r in active:
            print(f"    {r['id']:<16}  {r['workflow']:<24}  {_status_color(r['status'])}")


def _cmd_run(api: _API, args):
    result = api.post(f"/api/workflow/{args.workflow}/run",
                      {"trigger_kind": "manual", "actor": "ctl"})
    run_id = result.get("run_id")
    print(f"Queued  {run_id}")
    if args.follow:
        _follow_logs(api, run_id)


def _cmd_logs(api: _API, args):
    run_id = args.run_id
    run_data = api.get(f"/api/runs/{run_id}")
    run = run_data.get("run", {})
    status = run.get("status", "?")

    if status in ("queued", "running"):
        _follow_logs(api, run_id)
    else:
        data = api.get(f"/api/runs/{run_id}/log")
        for ln in data.get("lines", []):
            print(ln.get("line", ln) if isinstance(ln, dict) else ln)


def _follow_logs(api: _API, run_id: str):
    url = f"{api.url}/run/{run_id}/stream"
    req = urllib.request.Request(url)
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            for raw in r:
                line = raw.decode(errors="replace").rstrip()
                if line.startswith("data:"):
                    payload = line[5:].strip()
                    try:
                        obj = json.loads(payload)
                        print(obj.get("line", payload) if isinstance(obj, dict) else payload)
                    except Exception:
                        print(payload)
                elif line.startswith("event: done"):
                    break
    except KeyboardInterrupt:
        pass


# ---------------------------------------------------------------------------
# Monitor — top-like live view
# ---------------------------------------------------------------------------

_CLEAR  = "\033[H\033[2J"   # cursor home + clear screen
_ALT_ON  = "\033[?1049h"    # enter alternate screen buffer
_ALT_OFF = "\033[?1049l"    # leave alternate screen buffer
_HIDE_CURSOR = "\033[?25l"
_SHOW_CURSOR = "\033[?25h"


def _cmd_monitor(api: _API, args):
    import os, tty, termios

    interval = args.interval

    if _COLORS:
        sys.stdout.write(_ALT_ON + _HIDE_CURSOR)
        sys.stdout.flush()

    try:
        old_settings = termios.tcgetattr(sys.stdin)
        tty.setcbreak(sys.stdin.fileno())
        _monitor_loop(api, interval)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old_settings)
        except Exception:
            pass
        if _COLORS:
            sys.stdout.write(_SHOW_CURSOR + _ALT_OFF)
            sys.stdout.flush()


def _monitor_loop(api: _API, interval: float):
    last_refresh = 0.0
    while True:
        # Non-blocking key check
        if select.select([sys.stdin], [], [], 0)[0]:
            ch = sys.stdin.read(1)
            if ch in ("q", "Q"):
                return

        now = time.time()
        if now - last_refresh >= interval:
            _monitor_draw(api)
            last_refresh = now

        time.sleep(0.1)


def _monitor_draw(api: _API):
    try:
        data = api.get("/api/workflows")
        runs_data = api.get("/api/runs", limit=10)
    except SystemExit:
        return

    try:
        cols = os.get_terminal_size().columns
    except Exception:
        cols = 80

    workflows = data.get("workflows", [])
    stats = data.get("stats", {})
    active_runs = [r for r in runs_data.get("runs", []) if r["status"] in ("running", "queued")]

    out = []

    # Header
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    header = f"  csmakeci-server  {api.url}  {ts}"
    out.append(_c(_B, header))
    out.append(_c(_GRAY, "  " + "─" * (cols - 4)))

    # Stats line
    stat_line = (
        f"  workflows: {_c(_B, str(len(workflows)))}"
        f"   active: {_c(_YELLOW if stats.get('active_runs') else _GRAY, str(stats.get('active_runs', 0)))}"
        f"   pass rate: {_c(_GREEN, stats.get('pass_rate', '—'))}"
        f"   avg: {_c(_GRAY, stats.get('avg_duration', '—'))}"
        f"   runs (24h): {stats.get('runs_24h', '—')}"
    )
    out.append(stat_line)
    out.append("")

    # Pipelines table
    nw = max((len(wf["name"]) for wf in workflows), default=8)
    nw = max(nw, 8)
    out.append(_c(_DIM, f"  {'PIPELINE':<{nw}}  {'STATUS':<10}  {'AGE':<12}  {'LAST RUN':<10}  HISTORY"))
    out.append(_c(_GRAY, "  " + "─" * (cols - 4)))

    for wf in workflows:
        last = wf.get("last_run") or {}
        status = last.get("status", "never")
        run_id = (last.get("id") or "—")[:10]
        age = _rel(last.get("started_at"))
        sparkline = "".join(_spark(s) for s in (wf.get("sparkline") or [])[-20:])
        out.append(
            f"  {wf['name']:<{nw}}  {_status_color(status):<10}  "
            f"{_c(_GRAY, age):<12}  {_c(_GRAY, run_id):<10}  {sparkline}"
        )
        src = wf.get("source_path", "")
        if src:
            out.append(f"  {_c(_GRAY, os.path.dirname(src))}")

    # Active runs
    if active_runs:
        out.append("")
        out.append(_c(_DIM, f"  {'ACTIVE RUNS':<{nw}}"))
        out.append(_c(_GRAY, "  " + "─" * (cols - 4)))
        for r in active_runs:
            dur = _dur(r.get("started_at"), None)
            out.append(
                f"  {_c(_YELLOW, r['id']):<16}  {r['workflow']:<{nw}}  "
                f"{_status_color(r['status']):<10}  {_c(_GRAY, dur)}"
            )

    out.append("")
    out.append(_c(_GRAY, f"  [q] quit   refreshing every {args_interval}s"))

    if _COLORS:
        sys.stdout.write(_CLEAR + "\n".join(out) + "\n")
    else:
        print("\n".join(out))
    sys.stdout.flush()


# ugly but avoids passing args through the draw function
args_interval: float = 3.0


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def _rel(ts: float | None) -> str:
    if not ts:
        return "never"
    diff = time.time() - ts
    if diff < 60:    return "just now"
    if diff < 3600:  return f"{int(diff/60)}m ago"
    if diff < 86400: return f"{int(diff/3600)}h ago"
    return f"{int(diff/86400)}d ago"


def _dur(started: float | None, finished: float | None) -> str:
    if not started:
        return "—"
    secs = (finished or time.time()) - started
    m, s = int(secs // 60), int(secs % 60)
    return f"{m}m {s:02d}s"


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    global args_interval

    ap = argparse.ArgumentParser(
        prog="csmakeci-serverctl",
        description="Manage and monitor a running csmakeci-server.",
    )
    ap.add_argument("--url", default="http://127.0.0.1:8080",
                    metavar="URL", help="Server URL (default: http://127.0.0.1:8080)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    # autoscan
    p_scan = sub.add_parser("autoscan", help="Find and register pipelines under a path")
    p_scan.add_argument("path", help="Directory to scan recursively")

    # list
    sub.add_parser("list", help="List registered pipelines")

    # status
    sub.add_parser("status", help="Print server stats")

    # run
    p_run = sub.add_parser("run", help="Trigger a pipeline run")
    p_run.add_argument("workflow", help="Pipeline name")
    p_run.add_argument("-f", "--follow", action="store_true", help="Stream logs after queuing")

    # logs
    p_logs = sub.add_parser("logs", help="Print or stream logs for a run")
    p_logs.add_argument("run_id", help="Run ID")

    # monitor
    p_mon = sub.add_parser("monitor", help="Live top-like pipeline monitor")
    p_mon.add_argument("-n", "--interval", type=float, default=3.0,
                       metavar="SECS", help="Refresh interval in seconds (default: 3)")

    args = ap.parse_args()
    api = _API(args.url)
    args_interval = getattr(args, "interval", 3.0)

    dispatch = {
        "autoscan": _cmd_autoscan,
        "list":     _cmd_list,
        "status":   _cmd_status,
        "run":      _cmd_run,
        "logs":     _cmd_logs,
        "monitor":  _cmd_monitor,
    }
    dispatch[args.cmd](api, args)


if __name__ == "__main__":
    main()
