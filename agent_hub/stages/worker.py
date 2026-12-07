"""Hop 4: the actual consumer. One worker per model tier.

The worker body is where real business logic plugs in. It is deliberately a small
callable so each agent consumer can be run and scaled independently.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

import pika

from .. import topology
from ..config import Settings
from ..events import Task, now_iso
from ..mq import Publisher

log = logging.getLogger(__name__)

Handler = Callable[[Task], dict[str, Any] | None]


def echo_handler(task: Task) -> dict[str, Any]:
    """Placeholder business logic: proves the routing end to end."""
    return {"handled_by": task.model, "summary": f"{task.event.get('source')}/{task.event.get('kind')} processed"}


def make_worker(
    settings: Settings,
    publisher: Publisher,
    *,
    model: str,
    handler: Handler = echo_handler,
) -> Callable[[dict[str, Any], pika.spec.Basic.Deliver, pika.BasicProperties], None]:
    # Imported lazily so the pipeline still runs when no management state exists.
    def _hub():
        from ..management import Hub

        return Hub(settings)

    def _worker(envelope: dict[str, Any], method: pika.spec.Basic.Deliver, props: pika.BasicProperties) -> None:
        task = Task.from_dict(envelope["task"])
        started = time.perf_counter()
        result = handler(task) or {}
        elapsed = time.perf_counter() - started
        if settings.worker_mock_delay:
            time.sleep(settings.worker_mock_delay)

        # A handler that needs a human turns into a board card + pending decision.
        needs_human = bool(result.get("needs_human"))
        if needs_human:
            try:
                hub = _hub()
                hub.record_task_result(task.to_dict(), result)
                hub.heartbeat()
            except Exception:  # noqa: BLE001 - management must never break a worker
                log.exception("management handoff failed for task %s", task.task_id)

        log.info(
            "worker[%s] done %s in %.3fs -> %s",
            model,
            task.task_id[:12],
            elapsed,
            result.get("summary", "ok"),
        )
        publisher.publish(
            topology.EX_LIFECYCLE,
            f"lifecycle.task.completed.{model}",
            {
                "schema": "agent-hub/task-result/v1",
                "task_id": task.task_id,
                "model": model,
                "event_id": task.event.get("event_id"),
                "result": result,
                "needs_human": needs_human,
                "completed_at": now_iso(),
            },
            message_id=task.task_id,
            headers={"stage": "worker", "model": model},
        )

    return _worker
