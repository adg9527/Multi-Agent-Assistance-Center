"""Filesystem layout for the management layer.

Everything the butler wrote under a fixed repo root now lives under a single
configurable root (``MANAGEMENT_DIR``, default ``<state_dir>/management``), so the
Agent Hub keeps one state tree instead of two.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Paths:
    root: Path

    def _dir(self, *parts: str) -> Path:
        path = self.root.joinpath(*parts)
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def tasks(self) -> Path:
        return self._dir("tasks")

    @property
    def board(self) -> Path:
        return self.tasks / "board.json"

    @property
    def open_md(self) -> Path:
        return self.tasks / "open.md"

    @property
    def reports(self) -> Path:
        return self.root / "reports.json"

    @property
    def adopted(self) -> Path:
        return self._dir("decisions", "adopted")

    @property
    def backup(self) -> Path:
        return self._dir("decisions", "backup")

    @property
    def rejected(self) -> Path:
        return self._dir("decisions", "rejected")

    @property
    def outbox_pending(self) -> Path:
        return self._dir("outbox", "pending")

    @property
    def outbox_sent(self) -> Path:
        return self._dir("outbox", "sent")

    @property
    def outbox_failed(self) -> Path:
        return self._dir("outbox", "failed")

    @property
    def incidents(self) -> Path:
        return self._dir("incidents")

    @property
    def incident_state(self) -> Path:
        return self.root / "incidents.json"

    @property
    def daily(self) -> Path:
        return self._dir("logs", "daily")

    @property
    def patrol_log(self) -> Path:
        return self._dir("logs", "patrol")

    @property
    def patrol_state(self) -> Path:
        return self.root / "patrol.json"

    @property
    def locks(self) -> Path:
        return self._dir("locks")

    def lock(self, name: str) -> Path:
        return self.locks / (name + ".lock")


def build_paths(root: Path | str) -> Paths:
    path = Path(root).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    return Paths(root=path)
