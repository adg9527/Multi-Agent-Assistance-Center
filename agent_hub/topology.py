"""RabbitMQ topology for the agent-hub vhost.

Reuses the already-provisioned ``/agent-hub`` objects instead of creating a parallel
set of exchanges. The declared objects are idempotent: declaring them again with the
same arguments is a no-op.

Event flow
----------
    ingest ──raw.<source>──▶ agent.events ──▶ events.normalize
                                                  │
                                          normalized.<source>
                                                  ▼
                                            events.dispatch
                                                  │ decision-01
                                                  ▼
                                             decision.inbox   (JEV judge)
                                                  │ task.worker.<model>.<kind>
                                                  ▼
                                              agent.tasks ──▶ worker.claude.inbox
                                                          └──▶ worker.command.tasks
"""

from __future__ import annotations

from dataclasses import dataclass

# --- exchanges ---------------------------------------------------------------
EX_EVENTS = "agent.events"
EX_TASKS = "agent.tasks"
EX_MESSAGES = "agent.messages"
EX_KNOWLEDGE = "agent.knowledge"
EX_REVIEWS = "agent.reviews"
EX_APPROVALS = "agent.approvals"
EX_LIFECYCLE = "agent.lifecycle"
EX_DLX = "agent.dlx"

TOPIC_EXCHANGES = (EX_EVENTS, EX_TASKS, EX_KNOWLEDGE, EX_REVIEWS, EX_APPROVALS, EX_LIFECYCLE)
DIRECT_EXCHANGES = (EX_MESSAGES,)
FANOUT_EXCHANGES = (EX_DLX,)

# --- queues ------------------------------------------------------------------
Q_NORMALIZE = "events.normalize"
Q_DISPATCH = "events.dispatch"
Q_DECISION = "decision.inbox"
Q_WORKER_SMART = "worker.claude.inbox"
Q_WORKER_FAST = "worker.command.tasks"
Q_AUDIT = "audit.events"
Q_DEAD_LETTER = "agent.dead-letter"

# Quorum queues omit the dead-letter policy when they *are* the dead-letter sink,
# otherwise a failing message would loop back into the DLX forever.
QUEUE_ARGUMENTS: dict[str, dict] = {
    Q_NORMALIZE: {"x-queue-type": "quorum", "x-dead-letter-exchange": EX_DLX, "x-dead-letter-strategy": "at-most-once", "x-delivery-limit": 5},
    Q_DISPATCH: {"x-queue-type": "quorum", "x-dead-letter-exchange": EX_DLX, "x-dead-letter-strategy": "at-most-once", "x-delivery-limit": 5},
    Q_DECISION: {"x-queue-type": "quorum", "x-dead-letter-exchange": EX_DLX, "x-dead-letter-strategy": "at-most-once", "x-delivery-limit": 5},
    Q_WORKER_SMART: {"x-queue-type": "quorum", "x-dead-letter-exchange": EX_DLX, "x-dead-letter-strategy": "at-most-once", "x-delivery-limit": 5},
    Q_WORKER_FAST: {"x-queue-type": "quorum", "x-dead-letter-exchange": EX_DLX, "x-dead-letter-strategy": "at-most-once", "x-delivery-limit": 5},
    Q_AUDIT: {"x-queue-type": "quorum", "x-dead-letter-exchange": EX_DLX, "x-dead-letter-strategy": "at-most-once", "x-delivery-limit": 5},
    Q_DEAD_LETTER: {"x-queue-type": "quorum"},
}

# (exchange, routing_key, queue)
BINDINGS: tuple[tuple[str, str, str], ...] = (
    # ingress (raw events) and normalized fan-out
    (EX_EVENTS, "raw.#", Q_NORMALIZE),
    (EX_EVENTS, "normalized.#", Q_DISPATCH),
    # judge input and task fan-out
    (EX_MESSAGES, "decision-01", Q_DECISION),
    (EX_TASKS, "task.worker.claude.#", Q_WORKER_SMART),
    (EX_TASKS, "task.worker.command.#", Q_WORKER_FAST),
    # audit trail: everything
    (EX_EVENTS, "#", Q_AUDIT),
    (EX_TASKS, "#", Q_AUDIT),
    (EX_MESSAGES, "#", Q_AUDIT),
    (EX_KNOWLEDGE, "#", Q_AUDIT),
    (EX_REVIEWS, "#", Q_AUDIT),
    (EX_APPROVALS, "#", Q_AUDIT),
    (EX_LIFECYCLE, "#", Q_AUDIT),
    # dead letter sink
    (EX_DLX, "", Q_DEAD_LETTER),
)

# --- routing keys ------------------------------------------------------------
MODEL_CLAUDE = "claude"
MODEL_COMMAND = "command"


def raw_key(source: str, kind: str = "") -> str:
    return f"raw.{source}.{kind}" if kind else f"raw.{source}"


def normalized_key(source: str, kind: str = "") -> str:
    return f"normalized.{source}.{kind}" if kind else f"normalized.{source}"


def decision_key() -> str:
    return "decision-01"


def task_key(model: str, kind: str = "") -> str:
    base = f"task.worker.{model}"
    return f"{base}.{kind}" if kind else base


@dataclass(frozen=True)
class QueuePlan:
    """Everything that must exist for the pipeline to run."""

    topic_exchanges: tuple[str, ...] = TOPIC_EXCHANGES
    direct_exchanges: tuple[str, ...] = DIRECT_EXCHANGES
    fanout_exchanges: tuple[str, ...] = FANOUT_EXCHANGES
    queues: tuple[str, ...] = (
        Q_NORMALIZE,
        Q_DISPATCH,
        Q_DECISION,
        Q_WORKER_SMART,
        Q_WORKER_FAST,
        Q_AUDIT,
        Q_DEAD_LETTER,
    )
    bindings: tuple[tuple[str, str, str], ...] = BINDINGS
