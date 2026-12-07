"""Hop 2: triage normalized events and hand them to the decision (JEV) stage.

Keeps the judge pool decoupled from intake volume: dispatch is the only place that
decides *whether* an event is worth judging at all.
"""

from __future__ import annotations

import logging
from typing import Any

import pika

from .. import topology
from ..events import Event, now_iso
from ..mq import Publisher

log = logging.getLogger(__name__)

# Pure noise that agents should not be woken up for.
IGNORED_TITLES = ("", "(no subject)")


class Dispatcher:
    def __init__(self, publisher: Publisher) -> None:
        self._publisher = publisher

    def __call__(self, envelope: dict[str, Any], method: pika.spec.Basic.Deliver, props: pika.BasicProperties) -> None:
        event = Event.from_dict(envelope["event"])
        if not event.title.strip() or (event.title in IGNORED_TITLES and not event.body.strip()):
            log.info("dropping empty event %s", event.event_id[:12])
            return

        self._publisher.publish(
            topology.EX_MESSAGES,
            topology.decision_key(),
            {
                "schema": "agent-hub/decision-request/v1",
                "event": event.to_dict(),
                "dispatched_at": now_iso(),
            },
            message_id=event.event_id,
            headers={"stage": "dispatch", "source": event.source, "kind": event.kind},
        )
        log.info("dispatched %s/%s to %s", event.source, event.kind, topology.decision_key())
