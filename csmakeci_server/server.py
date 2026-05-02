"""Pure API server — no templates, no static files.

All responses are JSON or text/event-stream.
A separate csmakeci-ui process handles HTML rendering.
"""
from __future__ import annotations

import json
import pathlib
import threading
import time
import uuid
from typing import Any

from flask import Flask, Response, abort, jsonify, request, stream_with_context

from csmakeci_server import db, parser, worker
from csmakeci_server.parser import (
    build_flow_tree, build_section_map, collect_referenced_ids,
    extract_buckets, get_aspects_by_target, get_phases,
)
from csmakeci_server.modules import LocalModule
from csmakeci_server.modules.base import BaseModule

app = Flask(__name__)

_data_dir: pathlib.Path | None = None
_scan_jobs: dict[str, dict] = {}   # scan_id → {status, found, error, path}
_config: dict[str, Any] = {}
_module: BaseModule | None = None


def create_app(data_dir: pathlib.Path, config: dict | None = None) -> Flask:
    global _data_dir, _config, _module
    _data_dir = data_dir
    _config = config or {}

    _module = LocalModule()
    # Sync any .csmakeci files sitting next to the data dir on first boot.
    wf_dir = _sibling_workflows_dir(data_dir)
    if wf_dir.exists():
        LocalModule([wf_dir]).sync(db)

    worker.start_workers()
    return app


def _sibling_workflows_dir(data_dir: pathlib.Path) -> pathlib.Path:
    return data_dir.parent / "workflows"


def _m() -> BaseModule:
    assert _module is not None, "create_app() must be called first"
    return _module


# ---------------------------------------------------------------------------
# CORS — allow the UI server (or browser) to call the API
# ---------------------------------------------------------------------------

@app.after_request
def _cors(response):
    origins = (_config.get("cors_origins") or "*")
    response.headers["Access-Control-Allow-Origin"] = origins
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
    return response


@app.route("/api/<path:_>", methods=["OPTIONS"])
@app.route("/run/<path:_>/stream", methods=["OPTIONS"])
def _preflight(_):
    return "", 204


# ---------------------------------------------------------------------------
# Status / meta
# ---------------------------------------------------------------------------

@app.route("/api/status")
def api_status():
    stats = db.get_stats()
    workflows = db.list_workflows()
    active = [r for r in db.list_runs(limit=20) if r["status"] in ("running", "queued")]
    return jsonify({
        "status": "up",
        "version": _version(),
        "stats": stats,
        "workflow_count": len(workflows),
        "active_runs": active,
    })


# ---------------------------------------------------------------------------
# Workflows
# ---------------------------------------------------------------------------

@app.route("/api/workflows")
def api_list_workflows():
    workflows = db.list_workflows()
    for wf in workflows:
        runs = db.list_runs(wf["name"], limit=20)
        wf["recent_runs"] = runs
        wf["last_run"] = runs[0] if runs else None
        wf["sparkline"] = db.sparkline_statuses(wf["name"], 20)
    return jsonify({
        "workflows": workflows,
        "stats": db.get_stats(),
    })


@app.route("/api/workflows/<name>")
def api_get_workflow(name: str):
    wf = db.get_workflow(name)
    if not wf:
        abort(404)
    runs = db.list_runs(name, limit=20)
    wf["recent_runs"] = runs
    wf["last_run"] = runs[0] if runs else None
    wf["sparkline"] = db.sparkline_statuses(name, 20)

    sections = _parse_workflow_sections(wf)
    section_map = build_section_map(sections)
    phases = get_phases(sections)
    commands = [s for s in sections if s["type"] == "command"]
    subcommands = [s for s in sections if s["type"] == "subcommand"]
    aspects_by_target = get_aspects_by_target(sections)
    buckets = extract_buckets(sections)

    selected_cmd_id = request.args.get("cmd", "")
    selected_cmd = section_map.get(selected_cmd_id) if selected_cmd_id else None
    if not selected_cmd:
        selected_cmd = commands[0] if commands else None

    flow_tree: list = []
    referenced_ids: set = set()
    if selected_cmd:
        flow_tree = _normalize_flow_tree(build_flow_tree(selected_cmd, section_map))
        referenced_ids = collect_referenced_ids(selected_cmd, section_map)

    referenced_sections = [s for s in sections if s["id"] in referenced_ids and s["kind"] == "section"]
    referenced_aspects = [s for s in sections if s["kind"] == "aspect" and s.get("target") in referenced_ids]

    return jsonify({
        "workflow": wf,
        "sections": sections,
        "phases": phases,
        "commands": commands,
        "subcommands": subcommands,
        "selected_cmd": selected_cmd,
        "flow_tree": flow_tree,
        "aspects_by_target": {k: v for k, v in aspects_by_target.items()},
        "buckets": buckets,
        "referenced_sections": referenced_sections,
        "referenced_aspects": referenced_aspects,
    })


@app.route("/api/workflow/<name>/run", methods=["POST"])
def api_trigger_run(name: str):
    wf = db.get_workflow(name)
    if not wf:
        abort(404)
    data = request.json or {}
    run_id = db.create_run(
        workflow=name,
        trigger_kind=data.get("trigger_kind", "manual"),
        trigger_actor=data.get("actor", "api"),
        trigger_ref=data.get("ref", ""),
        trigger_sha=data.get("sha", ""),
    )
    worker.enqueue(
        run_id=run_id,
        workflow_name=name,
        workflow_path=wf.get("source_path") or "",
        csmake_command=data.get("command", ""),
        phases=data.get("phases", ""),
    )
    return jsonify({"run_id": run_id, "status": "queued"})


# ---------------------------------------------------------------------------
# Autoscan
# ---------------------------------------------------------------------------

@app.route("/api/autoscan", methods=["POST"])
def api_autoscan():
    """Start an async scan. Returns immediately with a scan_id to poll."""
    data = request.json or {}
    path = (data.get("path") or "").strip()
    if not path:
        return jsonify({"error": "path required"}), 400

    m = _m()
    if not m.can_autoscan():
        return jsonify({"error": f"module '{m.name}' does not support autoscan"}), 400

    scan_id = uuid.uuid4().hex
    _scan_jobs[scan_id] = {"status": "running", "path": path, "found": [], "error": None}

    def _run():
        try:
            found = m.autoscan(path)
            for wf in found:
                db.upsert_workflow(
                    name=wf["name"],
                    description=wf.get("description", ""),
                    source_path=wf["source_path"],
                    source_kind=m.name,
                )
            _scan_jobs[scan_id]["found"] = [w["name"] for w in found]
            _scan_jobs[scan_id]["status"] = "done"
        except Exception as e:
            _scan_jobs[scan_id]["error"] = str(e)
            _scan_jobs[scan_id]["status"] = "error"

    threading.Thread(target=_run, daemon=True).start()
    return jsonify({"scan_id": scan_id, "status": "running"}), 202


@app.route("/api/autoscan/<scan_id>")
def api_autoscan_status(scan_id: str):
    job = _scan_jobs.get(scan_id)
    if not job:
        abort(404)
    return jsonify({
        "scan_id": scan_id,
        "status": job["status"],
        "path": job["path"],
        "found": len(job["found"]),
        "workflows": job["found"],
        "error": job["error"],
    })


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

@app.route("/api/runs")
def api_list_runs():
    workflow = request.args.get("workflow")
    limit = int(request.args.get("limit", 50))
    runs = db.list_runs(workflow or None, limit=limit)
    return jsonify({"runs": runs})


@app.route("/api/runs/<run_id>")
def api_get_run(run_id: str):
    run = db.get_run(run_id)
    if not run:
        abort(404)
    steps = db.get_run_steps(run_id)
    phase_memory = db.get_phase_memory(run_id)
    with db.connect() as conn:
        artifacts = [dict(r) for r in conn.execute(
            "SELECT * FROM artifacts WHERE run_id=?", (run_id,)
        ).fetchall()]
    return jsonify({"run": run, "steps": steps, "phase_memory": phase_memory, "artifacts": artifacts})


@app.route("/api/runs/<run_id>/log")
def api_run_log(run_id: str):
    after = int(request.args.get("after", -1))
    lines = db.get_log_lines(run_id, after_seq=after)
    run = db.get_run(run_id)
    return jsonify({
        "lines": lines,
        "done": run is None or run["status"] not in ("queued", "running"),
    })


@app.route("/run/<run_id>/stream")
def run_stream(run_id: str):
    """SSE: streams log lines as they arrive."""
    if not db.get_run(run_id):
        abort(404)

    @stream_with_context
    def generate():
        last_seq = int(request.args.get("after", -1))
        while True:
            lines = db.get_log_lines(run_id, after_seq=last_seq)
            for ln in lines:
                last_seq = ln["seq"]
                yield f"event: log\ndata: {json.dumps(ln)}\n\n"
            run_row = db.get_run(run_id)
            if run_row and run_row["status"] not in ("queued", "running"):
                yield "event: done\ndata: {}\n\n"
                break
            time.sleep(0.4)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/runs/<run_id>/cancel", methods=["POST"])
def api_cancel_run(run_id: str):
    worker.cancel(run_id)
    return jsonify({"status": "cancelled"})


# ---------------------------------------------------------------------------
# Visualizer
# ---------------------------------------------------------------------------

@app.route("/api/visualize")
def api_visualize():
    workflow_name = request.args.get("workflow", "")
    file_path = request.args.get("file", "")
    selected_cmd_id = request.args.get("cmd", "")

    sections: list = []
    source_label = ""

    if workflow_name:
        wf = db.get_workflow(workflow_name)
        if wf and wf.get("source_path"):
            src = pathlib.Path(wf["source_path"])
            if src.exists():
                sections = parser.parse_csmake(src)
                source_label = wf["source_path"]
    elif file_path:
        sections = parser.parse_csmake(file_path)
        source_label = file_path

    section_map = build_section_map(sections)
    phases = get_phases(sections)
    aspects_by_target = get_aspects_by_target(sections)
    buckets = extract_buckets(sections)
    commands = [s for s in sections if s["type"] == "command"]
    subcommands = [s for s in sections if s["type"] == "subcommand"]

    selected_cmd = section_map.get(selected_cmd_id) if selected_cmd_id else None
    if not selected_cmd:
        selected_cmd = commands[0] if commands else None

    flow_tree: list = []
    referenced_ids: set = set()
    if selected_cmd:
        flow_tree = _normalize_flow_tree(build_flow_tree(selected_cmd, section_map))
        referenced_ids = collect_referenced_ids(selected_cmd, section_map)

    referenced_sections = [s for s in sections if s["id"] in referenced_ids and s["kind"] == "section"]
    referenced_aspects = [s for s in sections if s["kind"] == "aspect" and s.get("target") in referenced_ids]

    return jsonify({
        "source_label": source_label,
        "sections": sections,
        "phases": phases,
        "commands": commands,
        "subcommands": subcommands,
        "selected_cmd": selected_cmd,
        "flow_tree": flow_tree,
        "aspects_by_target": {k: v for k, v in aspects_by_target.items()},
        "buckets": buckets,
        "referenced_sections": referenced_sections,
        "referenced_aspects": referenced_aspects,
    })


# ---------------------------------------------------------------------------
# Environment variables
# ---------------------------------------------------------------------------

@app.route("/api/env")
def api_list_env():
    return jsonify({"env_vars": db.list_env_vars()})


@app.route("/api/env", methods=["POST"])
def api_add_env():
    data = request.json or {}
    name = (data.get("name") or "").strip()
    value = (data.get("value") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    db.upsert_env_var(name, value,
                      scope_kind=data.get("scope_kind", "org"),
                      scope_id=data.get("scope_id", ""))
    return jsonify({"status": "ok"})


@app.route("/api/env/<int:var_id>", methods=["DELETE"])
def api_delete_env(var_id: int):
    db.delete_env_var(var_id)
    return jsonify({"status": "ok"})


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

@app.route("/api/search")
def api_search():
    q = (request.args.get("q") or "").strip().lower()
    if not q:
        return jsonify([])
    results = []
    for wf in db.list_workflows():
        if q in wf["name"].lower() or q in (wf.get("description") or "").lower():
            results.append({"type": "workflow", "id": wf["name"], "label": wf["name"]})
    for run in db.list_runs(limit=200):
        if q in run["id"].lower():
            results.append({"type": "run", "id": run["id"],
                            "label": f"{run['id']} {run['workflow']}"})
    return jsonify(results[:20])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _normalize_flow_tree(raw: list) -> list:
    """Flatten parser's 3-level [columns→groups→nodes] into a flat node list.

    Parser returns: list of columns, each column is a list of parallel groups,
    each group is a list of node dicts {kind, section?, id?, children?}.
    Templates expect: flat list of {type, id, kind, children?} where type is
    'parallel_group' for concurrent steps, 'subcommand' for inline subcommands,
    or the section type string for regular steps.
    """
    result = []
    for column in raw:
        flat: list[dict] = []
        for group in column:
            for node in group:
                flat.append(_normalize_node(node))
        if len(flat) == 1:
            result.append(flat[0])
        elif len(flat) > 1:
            result.append({"type": "parallel_group", "children": flat})
    return result


def _normalize_node(node: dict) -> dict:
    kind = node.get("kind", "")
    if kind == "missing":
        return {"type": "missing", "id": node.get("id", ""), "kind": "missing"}
    sec = node.get("section", {})
    out = {
        "type": sec.get("type", ""),
        "id": sec.get("id", ""),
        "kind": sec.get("kind", ""),
    }
    if kind == "subcommand":
        out["children"] = _normalize_flow_tree(node.get("children", []))
    return out


def _parse_workflow_sections(wf: dict) -> list:
    src = wf.get("source_path", "")
    if src:
        p = pathlib.Path(src)
        if p.exists():
            return parser.parse_csmake(p)
    return []


def _version() -> str:
    from csmakeci_server import __version__
    return __version__
