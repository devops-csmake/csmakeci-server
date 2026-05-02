"""CLI entry point: csmakeci-server serve | status | validate | visualize"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys


def main():
    ap = argparse.ArgumentParser(
        prog="csmakeci-server",
        description="csmakeci-server — CI server for csmake workflows",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_serve = sub.add_parser("serve", help="Start the csmakeci server")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind host")
    p_serve.add_argument("--port", type=int, default=8080, help="Bind port")
    p_serve.add_argument("--data-dir", default="./data", metavar="DIR",
                         help="Directory for DB and logs (default: ./data)")
    p_serve.add_argument("--debug", action="store_true")

    p_status = sub.add_parser("status", help="Show server / run status")
    p_status.add_argument("--url", default="http://127.0.0.1:8080",
                          help="Server URL (default: http://127.0.0.1:8080)")
    p_status.add_argument("--data-dir", default=None, metavar="DIR",
                          help="Read DB directly (offline mode)")
    p_status.add_argument("--json", action="store_true", dest="as_json")

    p_val = sub.add_parser("validate", help="Validate a .csmakeci file")
    p_val.add_argument("file", help="Path to .csmakeci or csmakefile")

    p_viz = sub.add_parser("visualize", help="Open visualizer for a csmakefile in browser")
    p_viz.add_argument("file", help="Path to csmakefile or .csmakeci")
    p_viz.add_argument("--port", type=int, default=8081, help="Port to serve on")
    p_viz.add_argument("--host", default="127.0.0.1")

    args = ap.parse_args()

    if args.cmd == "serve":
        _cmd_serve(args)
    elif args.cmd == "status":
        _cmd_status(args)
    elif args.cmd == "validate":
        _cmd_validate(args)
    elif args.cmd == "visualize":
        _cmd_visualize(args)


# ---------------------------------------------------------------------------
# serve
# ---------------------------------------------------------------------------

def _cmd_serve(args):
    from csmakeci_server import db, server

    data_dir = pathlib.Path(args.data_dir).resolve()
    print(f"csmakeci-server {_version()}")
    print(f"  Server : http://{args.host}:{args.port}")
    print(f"  Data   : {data_dir}")
    print()

    db.init(data_dir)
    app = server.create_app(data_dir)
    app.run(host=args.host, port=args.port, debug=args.debug, threaded=True)


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

def _cmd_status(args):
    if args.data_dir:
        _status_offline(pathlib.Path(args.data_dir), as_json=args.as_json)
    else:
        _status_live(args.url, as_json=args.as_json)


def _status_live(url: str, as_json: bool = False):
    import urllib.request
    try:
        with urllib.request.urlopen(url + "/api/status", timeout=4) as resp:
            data = json.loads(resp.read())
    except Exception as e:
        print(f"Cannot reach {url}: {e}", file=sys.stderr)
        sys.exit(1)

    if as_json:
        print(json.dumps(data, indent=2))
        return

    stats = data.get("stats", {})
    _print_status_table(url, stats, data.get("workflow_count", 0),
                        data.get("active_runs", []))


def _status_offline(data_dir: pathlib.Path, as_json: bool = False):
    from csmakeci_server import db as _db
    _db.init(data_dir)
    stats = _db.get_stats()
    workflows = _db.list_workflows()
    active = [r for r in _db.list_runs(limit=50) if r["status"] in ("running", "queued")]
    if as_json:
        print(json.dumps({"stats": stats, "active_runs": active}, indent=2))
        return
    _print_status_table(f"(offline) {data_dir}", stats, len(workflows), active)


def _print_status_table(server_label: str, stats: dict, wf_count: int, active: list):
    print(f"  csmakeci {_version()}")
    print(f"  Server     : {server_label}")
    print(f"  Workflows  : {wf_count}")
    print(f"  Active runs: {stats.get('active_runs', 0)}")
    print(f"  Queued     : {stats.get('queued', 0)}")
    print(f"  Pass rate  : {stats.get('pass_rate', '—')} (24h)")
    print(f"  Avg dur    : {stats.get('avg_duration', '—')} (24h)")
    if active:
        print()
        print("  Active:")
        for r in active:
            wf = r.get("workflow", "")
            sid = r.get("id", "")
            st = r.get("status", "")
            print(f"    {sid:<16}  {wf:<24}  {st}")


# ---------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------

def _cmd_validate(args):
    from csmakeci_server import parser as _parser
    p = pathlib.Path(args.file)
    if not p.exists():
        print(f"Not found: {p}", file=sys.stderr)
        sys.exit(1)

    sections = _parser.parse_csmake(p)
    if not sections:
        print(f"Warning: no sections found in {p.name}")
        sys.exit(0)

    commands = [s for s in sections if s["type"] == "command"]
    jobs = [s for s in sections if s["type"] == "Job"]
    workflows = [s for s in sections if s["type"] == "Workflow"]

    print(f"Parsed {len(sections)} section(s) in {p.name}")
    print()
    for s in sections:
        if s["kind"] == "special":
            print(f"  [{s['type']}]")
        elif s["kind"] == "aspect":
            print(f"  [&{s['type']}@{s['id']}]  ({len(s['options'])} keys)")
        else:
            print(f"  [{s['type']}@{s['id'] or '(default)'}]  ({len(s['options'])} keys)")

    warnings = []
    if not commands:
        warnings.append("No [command@...] sections — nothing to run")
    if not workflows and not jobs:
        warnings.append("No [Workflow@...] or [Job@...] sections")

    if warnings:
        print()
        for w in warnings:
            print(f"  Warning: {w}")

    print()
    print("  OK")


# ---------------------------------------------------------------------------
# visualize
# ---------------------------------------------------------------------------

def _cmd_visualize(args):
    import threading
    import webbrowser

    from csmakeci_server import db as _db, server

    data_dir = pathlib.Path(".csmakeci-tmp-viz").resolve()
    _db.init(data_dir)

    file_path = pathlib.Path(args.file).resolve()
    if not file_path.exists():
        print(f"Not found: {file_path}", file=sys.stderr)
        sys.exit(1)

    app = server.create_app(data_dir)
    url = f"http://{args.host}:{args.port}/visualize?file={file_path}"
    threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    print(f"  Visualizer: {url}")
    print("  Press Ctrl-C to stop.")
    app.run(host=args.host, port=args.port, debug=False, threaded=True)


def _version() -> str:
    from csmakeci_server import __version__
    return __version__


if __name__ == "__main__":
    main()
