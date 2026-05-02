"""Base module interface.

A module is responsible for one source of pipelines.  The local module
handles the filesystem; future modules handle GitHub, GitLab, etc.

The core server has no opinions about where pipelines come from or how
they are watched — all of that lives here.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Callable


class BaseModule(ABC):
    name: str = "base"

    # ------------------------------------------------------------------
    # Discovery — required
    # ------------------------------------------------------------------

    @abstractmethod
    def discover(self) -> list[dict[str, Any]]:
        """Return metadata dicts for all known pipelines.

        Each dict must have: name, source_path.
        Optional: description.
        """

    def sync(self, db_module) -> int:
        """Sync discovered pipelines into the database. Returns count synced."""
        count = 0
        for wf in self.discover():
            db_module.upsert_workflow(
                name=wf["name"],
                description=wf.get("description", ""),
                source_path=wf["source_path"],
                source_kind=self.name,
            )
            count += 1
        return count

    # ------------------------------------------------------------------
    # Autoscan — optional
    # ------------------------------------------------------------------

    def can_autoscan(self) -> bool:
        return False

    def autoscan(self, path: str) -> list[dict[str, Any]]:
        """Walk path and return metadata dicts for every pipeline found.

        Only called if can_autoscan() returns True.
        """
        raise NotImplementedError

    # ------------------------------------------------------------------
    # Watch — optional
    #
    # When active, the module calls trigger(workflow_name, trigger_kind)
    # whenever it detects a change that should start a run.
    # ------------------------------------------------------------------

    def can_watch(self) -> bool:
        return False

    def start_watch(self, trigger: Callable[[str, str], None]) -> None:
        """Start watching for changes.  Non-blocking — runs in a thread.

        trigger(workflow_name, kind) where kind is e.g. 'file_change',
        'git_commit'.
        """
        raise NotImplementedError

    def stop_watch(self) -> None:
        raise NotImplementedError
