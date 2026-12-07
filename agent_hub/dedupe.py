"""Dedupe guard so polling/webhook retries never enqueue the same event twice."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

log = logging.getLogger(__name__)


class DedupeStore:
    """Small JSON file backed TTL set. Single-writer per file; fine for a local hub."""

    def __init__(self, path: Path, ttl_seconds: int) -> None:
        self._path = path
        self._ttl = ttl_seconds
        self._seen: dict[str, float] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            now = time.time()
            self._seen = {k: float(v) for k, v in raw.items() if now - float(v) < self._ttl}
        except (ValueError, OSError) as exc:
            log.warning("could not read dedupe store %s: %s", self._path, exc)
            self._seen = {}

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._seen), encoding="utf-8")
        tmp.replace(self._path)

    def seen_or_add(self, key: str) -> bool:
        """Return True when the key was already present; otherwise record it."""
        now = time.time()
        expired = [k for k, ts in self._seen.items() if now - ts >= self._ttl]
        for k in expired:
            self._seen.pop(k, None)
        if key in self._seen:
            return True
        self._seen[key] = now
        self._save()
        return False

    def contains(self, key: str) -> bool:
        timestamp = self._seen.get(key)
        return timestamp is not None and time.time() - timestamp < self._ttl

    def __len__(self) -> int:
        return len(self._seen)
