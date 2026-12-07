"""Publish intake events onto the raw.* routing keys."""

from __future__ import annotations

import logging
from threading import Lock
from typing import Any

from . import topology
from .dedupe import DedupeStore
from .events import Event, now_iso
from .mq import Publisher

log = logging.getLogger(__name__)


class Intake:
    def __init__(self, publisher: Publisher, dedupe: DedupeStore) -> None:
        self._publisher = publisher
        self._dedupe = dedupe
        self._lock = Lock()

    def submit(self, event: Event, *, duplicate_key: str | None = None) -> bool:
        """Publish one event to raw.<source>.<kind>. Returns False when deduped."""
        key = duplicate_key or event.dedupe_key
        envelope: dict[str, Any] = {
            "schema": "agent-hub/event/v1",
            "event": event.to_dict(),
            "published_at": now_iso(),
        }
        routing_key = topology.raw_key(event.source, event.kind)
        with self._lock:
            if self._dedupe.contains(key):
                log.info("duplicate %s event dropped (key=%s)", event.source, key[:12])
                return False
            self._publisher.publish(
                topology.EX_EVENTS,
                routing_key,
                envelope,
                message_id=event.event_id,
                headers={"source": event.source, "kind": event.kind, "dedupe-key": key},
            )
            self._dedupe.seen_or_add(key)
        log.info("enqueued %s -> %s (%s)", event.source, routing_key, event.event_id[:12])
        return True
