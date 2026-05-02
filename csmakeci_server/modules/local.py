"""Local filesystem module.

Discovers pipelines by scanning directories for .csmakeci files.
Supports autoscan (recursive walk) and file/commit watching (polling;
uses watchdog for inotify/FSEvents if installed, falls back gracefully).
"""
from __future__ import annotations

import pathlib
import threading
import time
from typing import Any, Callable

from csmakeci_server.modules.base import BaseModule
from csmakeci_server import parser


class LocalModule(BaseModule):
    name = "local"

    def __init__(self, paths: list[str | pathlib.Path] | None = None):
        # Paths that this instance actively monitors.
        self._paths: list[pathlib.Path] = [pathlib.Path(p) for p in (paths or [])]
        self._watch_thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------

    def discover(self) -> list[dict[str, Any]]:
        results = []
        for base in self._paths:
            results.extend(_scan(base, recursive=False))
        return results

    # ------------------------------------------------------------------
    # Autoscan
    # ------------------------------------------------------------------

    def can_autoscan(self) -> bool:
        return True

    def autoscan(self, path: str) -> list[dict[str, Any]]:
        """Recursively find every .csmakeci file under path."""
        return _scan(pathlib.Path(path).expanduser().resolve(), recursive=True)

    # ------------------------------------------------------------------
    # Watch
    # ------------------------------------------------------------------

    def can_watch(self) -> bool:
        return True

    def start_watch(self, trigger: Callable[[str, str], None]) -> None:
        self._stop_event.clear()
        self._watch_thread = threading.Thread(
            target=self._watch_loop, args=(trigger,), daemon=True
        )
        self._watch_thread.start()

    def stop_watch(self) -> None:
        self._stop_event.set()
        if self._watch_thread:
            self._watch_thread.join(timeout=5)

    def _watch_loop(self, trigger: Callable[[str, str], None]) -> None:
        try:
            from watchdog.observers import Observer
            from watchdog.events import FileSystemEventHandler

            class _Handler(FileSystemEventHandler):
                def __init__(self, workflows: list[dict], trig):
                    self._path_to_wf = {w["source_path"]: w["name"] for w in workflows}
                    self._trig = trig

                def on_modified(self, event):
                    if event.is_directory:
                        return
                    name = self._path_to_wf.get(event.src_path)
                    if name:
                        self._trig(name, "file_change")

            workflows = self.discover()
            observer = Observer()
            handler = _Handler(workflows, trigger)
            for wf in workflows:
                p = pathlib.Path(wf["source_path"])
                observer.schedule(handler, str(p.parent), recursive=False)
            observer.start()
            self._stop_event.wait()
            observer.stop()
            observer.join()

        except ImportError:
            # watchdog not installed — fall back to polling
            self._poll_loop(trigger)

    def _poll_loop(self, trigger: Callable[[str, str], None]) -> None:
        """Fallback: poll mtime of each workflow file and .git/COMMIT_EDITMSG."""
        mtimes: dict[str, float] = {}

        while not self._stop_event.wait(timeout=2):
            for wf in self.discover():
                src = wf["source_path"]
                name = wf["name"]
                p = pathlib.Path(src)
                try:
                    mtime = p.stat().st_mtime
                except OSError:
                    continue
                if src in mtimes and mtime != mtimes[src]:
                    trigger(name, "file_change")
                mtimes[src] = mtime

                # Detect git commits by watching COMMIT_EDITMSG
                commit_msg = p.parent / ".git" / "COMMIT_EDITMSG"
                key = f"{src}:commit"
                try:
                    cmtime = commit_msg.stat().st_mtime
                except OSError:
                    continue
                if key in mtimes and cmtime != mtimes[key]:
                    trigger(name, "git_commit")
                mtimes[key] = cmtime


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

def _scan(base: pathlib.Path, recursive: bool) -> list[dict[str, Any]]:
    if not base.exists():
        return []
    glob = base.rglob("*.csmakeci") if recursive else base.glob("*.csmakeci")
    results = []
    for p in sorted(glob):
        try:
            sections = parser.parse_csmake(p)
        except Exception:
            continue
        wf_meta = next((s for s in sections if s["type"] == "Workflow"), None)
        results.append({
            "name": p.stem,
            "description": (wf_meta or {}).get("options", {}).get("description", ""),
            "source_path": str(p.resolve()),
        })
    return results
