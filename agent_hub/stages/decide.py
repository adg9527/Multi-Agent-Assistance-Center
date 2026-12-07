"""Hop 3: JEV judges the event and routes it to the right model's task queue."""

from __future__ import annotations

import logging
from typing import Any

import pika

from .. import topology
from ..config import Settings
from ..events import Event, Task, new_id, now_iso
from ..judge import Judge, apply_policy
from ..mq import Publisher
from ..usage import UsageLedger

log = logging.getLogger(__name__)

QUEUE_BY_MODEL = {
    topology.MODEL_CLAUDE: (topology.EX_TASKS, topology.Q_WORKER_SMART),
    topology.MODEL_COMMAND: (topology.EX_TASKS, topology.Q_WORKER_FAST),
}


class Decider:
    def __init__(self, publisher: Publisher, judge: Judge, settings: Settings) -> None:
        self._publisher = publisher
        self._judge = judge
        self._settings = settings
        self._usage = UsageLedger(settings.state_dir / "usage.jsonl")

    def __call__(self, envelope: dict[str, Any], method: pika.spec.Basic.Deliver, props: pika.BasicProperties) -> None:
        event = Event.from_dict(envelope["event"])
        verdict = self._judge.judge(event)
        verdict = apply_policy(verdict, self._settings, event.kind)

        _exchange, queue = QUEUE_BY_MODEL[verdict.model]
        task = Task(
            task_id=new_id(),
            event=event.to_dict(),
            verdict=verdict.to_dict(),
            queue=queue,
            model=verdict.model,
            trace=[f"judged:{verdict.judge}", f"complexity:{verdict.complexity}"],
        )
        routing_key = topology.task_key(verdict.model, event.kind)

        if verdict.usage:
            try:
                self._usage.record(
                    task_id=task.task_id,
                    role="judge",
                    model=self._settings.jev_model,
                    usage=verdict.usage,
                    event_id=event.event_id,
                    title=event.title,
                )
            except OSError:
                log.warning("usage ledger write failed", exc_info=True)

        self._publisher.publish(
            topology.EX_TASKS,
            routing_key,
            {"schema": "agent-hub/task/v1", "task": task.to_dict(), "routed_at": now_iso()},
            message_id=task.task_id,
            headers={
                "stage": "decide",
                "model": verdict.model,
                "complexity": verdict.complexity,
                "priority": verdict.priority,
                "confidence": f"{verdict.confidence:.2f}",
            },
        )
        log.info(
            "JEV %s/%s -> %s (complexity=%s conf=%.2f prio=%s) %s",
            event.source,
            event.kind,
            routing_key,
            verdict.complexity,
            verdict.confidence,
            verdict.priority,
            f"{verdict.latency_ms}ms",
        )
