"""JEV judge: decides complexity, model tier and destination topic for each event."""

from __future__ import annotations

import json
import logging
import re
import time
from abc import ABC, abstractmethod
from typing import Any

import requests

from . import topology
from .config import Settings
from .events import Event, Verdict, squeeze, token_usage

log = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You are JEV, a triage judge for an engineering agent hub. "
    "Classify the incoming event and reply with strict JSON only:\n"
    '{"complexity":"simple|complex","priority":"low|normal|high|urgent",'
    '"tags":["..."],"confidence":0.0-1.0,"reason":"one short sentence"}\n'
    "simple = acknowledgements, notifications, simple lookups, single-file changes. "
    "complex = cross-module changes, security, architecture, migrations, ambiguous or high-risk work."
)

COMPLEX_HINTS = re.compile(
    r"\b(security|vulnerab|migrat|refactor|architecture|design|race condition|deadlock|"
    r"performance|memory leak|breaking change|data loss|rollback|incident|outage|root cause)\b",
    re.IGNORECASE,
)
SIMPLE_HINTS = re.compile(
    r"\b(typo|readme|docs?|comment|lint|format|rename|bump|version|changelog|"
    r"ack|thanks|received|noted|fyi|ping)\b",
    re.IGNORECASE,
)
URGENT_HINTS = re.compile(r"\b(urgent|asap|critical|p0|p1|down|outage|prod)\b", re.IGNORECASE)
TRIVIAL_SUBJECT = re.compile(r"^(re:\s*)?(hi|hello|thanks|ok|fyi)\b", re.IGNORECASE)


class Judge(ABC):
    name = "base"

    @abstractmethod
    def judge(self, event: Event) -> Verdict: ...


class HeuristicJudge(Judge):
    """Deterministic baseline. Works with zero external dependencies."""

    name = "heuristic"

    def __init__(self, settings: Settings) -> None:
        self.complex_labels = {label.lower() for label in settings.gitlab_complex_labels}

    def judge(self, event: Event) -> Verdict:
        started = time.perf_counter()
        text = f"{event.title} {event.body}"
        labels = {label.lower() for label in event.labels}
        tags: list[str] = []
        score = 0

        if labels & self.complex_labels:
            score += 3
            tags.append("complex-label")
        if COMPLEX_HINTS.search(text):
            score += 2
            tags.append("complex-keyword")
        if SIMPLE_HINTS.search(text) and score == 0:
            score -= 2
            tags.append("simple-keyword")
        if TRIVIAL_SUBJECT.search(event.title):
            score -= 2
            tags.append("trivial-subject")

        if event.source == "gitlab":
            if event.kind == "pipeline":
                score -= 1
            if len(event.body) > 1500:
                score += 2
                tags.append("long-body")
            if event.kind in {"push", "tag_push"}:
                score += 1
        elif event.source == "email":
            if len(event.body) > 3000:
                score += 1
                tags.append("long-email")
            if "?" in event.body and len(event.body) < 400:
                score += 1

        urgent = bool(URGENT_HINTS.search(text))
        complexity = "complex" if score >= 2 else "simple"
        confidence = 0.9 if abs(score) >= 3 else (0.75 if abs(score) == 2 else 0.55)
        reason = f"score={score} hints={','.join(tags) or 'none'}"

        return Verdict(
            complexity=complexity,
            model=topology.MODEL_CLAUDE if complexity == "complex" else topology.MODEL_COMMAND,
            topic=topology.task_key(topology.MODEL_CLAUDE if complexity == "complex" else topology.MODEL_COMMAND, event.kind),
            confidence=confidence,
            reason=reason,
            priority="urgent" if urgent else ("high" if complexity == "complex" else "normal"),
            tags=tags,
            judge=self.name,
            latency_ms=int((time.perf_counter() - started) * 1000),
        )


class _LLMJudge(Judge):
    """Shared POST-JSON plumbing for OpenAI-compatible and bespoke HTTP judges."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._fallback = HeuristicJudge(settings)

    @abstractmethod
    def _call(self, prompt: str) -> dict[str, Any]: ...

    def judge(self, event: Event) -> Verdict:
        started = time.perf_counter()
        prompt = (
            f"source={event.source}\nkind={event.kind}\nactor={event.actor}\n"
            f"project={event.project}\nlabels={','.join(event.labels)}\n"
            f"title={event.title}\nbody={squeeze(event.body, 2000)}"
        )
        try:
            data = self._call(prompt)
        except Exception as exc:  # noqa: BLE001 - never let the judge stop intake
            log.warning("judge %s failed (%s), falling back to heuristic", self.name, exc)
            fallback = self._fallback.judge(event)
            fallback.reason = f"fallback after {self.name} error: {exc!s:.160}"
            return fallback

        complexity = str(data.get("complexity", "")).strip().lower()
        if complexity not in {"simple", "complex"}:
            log.warning("judge %s returned bad complexity %r, using heuristic", self.name, complexity)
            fallback = self._fallback.judge(event)
            fallback.reason = f"fallback after invalid complexity {complexity!r}"
            if self.name == "openai":
                fallback.usage = data.get("_provider_usage", {})
            return fallback

        model = topology.MODEL_CLAUDE if complexity == "complex" else topology.MODEL_COMMAND
        try:
            confidence = float(data.get("confidence", 0.6))
        except (TypeError, ValueError):
            confidence = 0.6
        priority = str(data.get("priority", "normal")).strip().lower()
        if priority not in {"low", "normal", "high", "urgent"}:
            priority = "high" if complexity == "complex" else "normal"
        tags = data.get("tags") or []
        if not isinstance(tags, list):
            tags = [str(tags)]

        return Verdict(
            complexity=complexity,
            model=model,
            topic=topology.task_key(model, event.kind),
            confidence=max(0.0, min(1.0, confidence)),
            reason=squeeze(str(data.get("reason", "")), 300) or f"judged by {self.name}",
            priority=priority,
            tags=[squeeze(str(t), 40) for t in tags][:8],
            usage=data.get("_provider_usage", {}) if self.name == "openai" else {},
            judge=self.name,
            latency_ms=int((time.perf_counter() - started) * 1000),
        )


class OpenAIJudge(_LLMJudge):
    """Any /v1/chat/completions endpoint that supports response_format=json_object."""

    name = "openai"

    def _call(self, prompt: str) -> dict[str, Any]:
        url = self.settings.jev_base_url.rstrip("/") + "/chat/completions"
        response = requests.post(
            url,
            timeout=self.settings.jev_timeout,
            headers={"Authorization": f"Bearer {self.settings.jev_api_key}", "Content-Type": "application/json"},
            json={
                "model": self.settings.jev_model,
                "temperature": 0,
                **({"reasoning_effort": self.settings.reasoning_effort} if self.settings.reasoning_effort else {}),
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
            },
        )
        response.raise_for_status()
        payload = response.json()
        verdict = _parse_json(payload["choices"][0]["message"]["content"])
        verdict["_provider_usage"] = token_usage(payload)
        return verdict


class HTTPJudge(_LLMJudge):
    """Bring-your-own endpoint: POST {source,kind,title,body,...} and read the same verdict JSON."""

    name = "http"

    def _call(self, prompt: str) -> dict[str, Any]:
        response = requests.post(
            self.settings.jev_base_url,
            timeout=self.settings.jev_timeout,
            headers={"Authorization": f"Bearer {self.settings.jev_api_key}", "Content-Type": "application/json"},
            json={"model": self.settings.jev_model, "prompt": prompt},
        )
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict) and isinstance(payload.get("result"), dict):
            return payload["result"]
        if isinstance(payload, dict) and isinstance(payload.get("verdict"), dict):
            return payload["verdict"]
        return payload


def _parse_json(content: str) -> dict[str, Any]:
    """Tolerate fenced or prefixed JSON from the model."""
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            raise
        parsed = json.loads(match.group(0))
    if not isinstance(parsed, dict):
        raise ValueError(f"judge returned {type(parsed).__name__}, expected object")
    return parsed


def build_judge(settings: Settings) -> Judge:
    backend = settings.jev_backend
    # "mock" is the alias for the dependency-free deterministic judge.
    if backend in {"heuristic", "mock", "rule"}:
        return HeuristicJudge(settings)
    if backend == "openai":
        if not settings.jev_base_url:
            raise ValueError("JEV_BACKEND=openai requires JEV_BASE_URL")
        return OpenAIJudge(settings)
    if backend == "http":
        if not settings.jev_base_url:
            raise ValueError("JEV_BACKEND=http requires JEV_BASE_URL")
        return HTTPJudge(settings)
    raise ValueError(f"unknown JEV_BACKEND={backend!r} (expected heuristic|openai|http)")


def apply_policy(verdict: Verdict, settings: Settings, kind: str = "") -> Verdict:
    """Low-confidence or urgent verdicts escalate to the smart model."""
    if verdict.model == topology.MODEL_COMMAND:
        should_escalate = verdict.confidence < settings.jev_min_confidence or verdict.priority == "urgent"
        if should_escalate:
            verdict.model = topology.MODEL_CLAUDE
            verdict.complexity = "complex"
            verdict.topic = topology.task_key(topology.MODEL_CLAUDE, kind)
            verdict.reason = f"escalated (confidence={verdict.confidence:.2f}, priority={verdict.priority}); {verdict.reason}"
    return verdict
