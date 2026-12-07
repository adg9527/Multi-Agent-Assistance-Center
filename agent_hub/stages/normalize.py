"""Hop 1: validate and normalize raw intake events."""

from __future__ import annotations

import logging
from typing import Any

import pika

from .. import topology
from ..events import Event, now_iso
from ..mq import Publisher

log = logging.getLogger(__name__)


class Normalizer:
    def __init__(self, publisher: Publisher) -> None:
        self._publisher = publisher

    def __call__(self, envelope: dict[str, Any], method: pika.spec.Basic.Deliver, props: pika.BasicProperties) -> None:
        raw = envelope.get("event")
        if not isinstance(raw, dict):
            raise ValueError("raw envelope has no 'event' object")
        event = Event.from_dict(raw)
        if event.source not in {"gitlab", "email"}:
            raise ValueError(f"unknown event source {event.source!r}")

        normalized = {
            "schema": "agent-hub/normalized/v1",
            "event": event.to_dict(),
            "normalized_at": now_iso(),
            "source_message_id": props.message_id,
        }
        routing_key = topology.normalized_key(event.source, event.kind)
        self._publisher.publish(
            topology.EX_EVENTS,
            routing_key,
            normalized,
            message_id=event.event_id,
            headers={"stage": "normalize", "source": event.source, "kind": event.kind},
        )
        log.info("normalized %s/%s -> %s", event.source, event.kind, routing_key)
