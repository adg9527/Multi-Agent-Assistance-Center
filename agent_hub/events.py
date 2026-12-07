"""Normalized event envelope shared by every hop of the pipeline."""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Literal

Source = Literal["gitlab", "email"]

COMPLEXITY = ("simple", "complex")
MODELS = ("command", "claude")

WS_RE = re.compile(r"\s+")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id() -> str:
    return uuid.uuid4().hex


def digest(*parts: str) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode("utf-8", "replace"))
        h.update(b"\x1f")
    return h.hexdigest()


def squeeze(text: str, limit: int = 4000) -> str:
    return WS_RE.sub(" ", text or "").strip()[:limit]


@dataclass
class Event:
    """A single intake event (GitLab webhook or email) before judging."""

    source: str
    kind: str
    title: str
    body: str
    event_id: str = field(default_factory=new_id)
    dedupe_key: str = ""
    received_at: str = field(default_factory=now_iso)
    actor: str = ""
    url: str = ""
    project: str = ""
    labels: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.source = self.source.strip().lower()
        self.kind = squeeze(self.kind, 80) or "unknown"
        self.title = squeeze(self.title, 300)
        self.body = squeeze(self.body)
        if not self.dedupe_key:
            self.dedupe_key = digest(self.source, self.kind, self.title, self.body)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Event:
        allowed = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in allowed})


def token_usage(response: dict[str, Any]) -> dict[str, int]:
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return {}
    return {key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")
            if type(usage.get(key)) is int and usage[key] >= 0}


@dataclass
class Verdict:
    """JEV model output: how this event should be routed."""

    complexity: str
    model: str
    topic: str
    confidence: float
    reason: str
    priority: str = "normal"
    tags: list[str] = field(default_factory=list)
    judge: str = "heuristic"
    latency_ms: int = 0
    usage: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if not self.usage:
            data.pop("usage")
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Verdict:
        allowed = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in allowed})


@dataclass
class Task:
    """Message handed to a worker once the judge has decided the route."""

    task_id: str
    event: dict[str, Any]
    verdict: dict[str, Any]
    queue: str
    model: str
    attempt: int = 1
    created_at: str = field(default_factory=now_iso)
    trace: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Task:
        allowed = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in allowed})
