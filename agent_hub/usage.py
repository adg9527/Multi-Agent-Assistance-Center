"""Provider token usage: append-only ledger, pricing and per-agent/task reports."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import Settings
from .events import now_iso, squeeze

ROLES = ("judge", "fast", "smart")


@dataclass(frozen=True)
class PriceBook:
    """Per-role prices in currency units per one million tokens."""

    currency: str = "USD"
    input: dict[str, float] = field(default_factory=dict)
    output: dict[str, float] = field(default_factory=dict)

    @classmethod
    def from_settings(cls, settings: Settings) -> PriceBook:
        return cls(
            currency=(settings.price_currency or "USD").strip() or "USD",
            input={
                "judge": settings.price_judge_input,
                "fast": settings.price_fast_input,
                "smart": settings.price_smart_input,
            },
            output={
                "judge": settings.price_judge_output,
                "fast": settings.price_fast_output,
                "smart": settings.price_smart_output,
            },
        )

    def cost(self, role: str, prompt_tokens: int, completion_tokens: int) -> float:
        return (
            prompt_tokens * self.input.get(role, 0.0)
            + completion_tokens * self.output.get(role, 0.0)
        ) / 1_000_000

    def has_any(self) -> bool:
        return any(value > 0 for value in (*self.input.values(), *self.output.values()))

    def has_smart(self) -> bool:
        return self.input.get("smart", 0.0) > 0 or self.output.get("smart", 0.0) > 0


def _token_count(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


def _parse_ts(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class UsageLedger:
    """Append-only JSONL ledger shared by the judge and every worker process."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def record(
        self,
        *,
        task_id: str,
        role: str,
        model: str,
        usage: dict[str, Any],
        event_id: str = "",
        title: str = "",
        attempt: int = 1,
    ) -> dict[str, Any] | None:
        if role not in ROLES:
            raise ValueError(f"unknown usage role: {role!r}")
        prompt = _token_count(usage.get("prompt_tokens"))
        completion = _token_count(usage.get("completion_tokens"))
        total = _token_count(usage.get("total_tokens")) or prompt + completion
        if not (prompt or completion or total):
            return None
        record = {
            "ts": now_iso(),
            "task_id": str(task_id),
            "event_id": str(event_id or ""),
            "title": squeeze(str(title or ""), 120),
            "role": role,
            "model": str(model or ""),
            "attempt": _token_count(attempt) or 1,
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": total,
        }
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
        return record

    def records(self) -> list[dict[str, Any]]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        out: list[dict[str, Any]] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict) or record.get("role") not in ROLES:
                continue
            prompt = _token_count(record.get("prompt_tokens"))
            completion = _token_count(record.get("completion_tokens"))
            record["prompt_tokens"] = prompt
            record["completion_tokens"] = completion
            record["total_tokens"] = _token_count(record.get("total_tokens")) or prompt + completion
            out.append(record)
        return out

    def summary(self, prices: PriceBook | None = None, days: int | None = None) -> dict[str, Any]:
        prices = prices or PriceBook()
        cutoff = None
        if days and days > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(days=days)

        agents: dict[str, dict[str, Any]] = {
            role: {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                   "total_tokens": 0, "cost": 0.0, "models": set()}
            for role in ROLES
        }
        tasks: dict[str, dict[str, Any]] = {}
        calls = 0
        skipped = 0

        for record in self.records():
            if cutoff is not None:
                stamp = _parse_ts(record.get("ts"))
                if stamp is None or stamp < cutoff:
                    skipped += 1
                    continue
            task_id = str(record.get("task_id") or "").strip()
            if not task_id:
                skipped += 1
                continue
            role = str(record["role"])
            prompt = record["prompt_tokens"]
            completion = record["completion_tokens"]
            total = record["total_tokens"]
            cost = prices.cost(role, prompt, completion)

            agent = agents[role]
            agent["calls"] += 1
            agent["prompt_tokens"] += prompt
            agent["completion_tokens"] += completion
            agent["total_tokens"] += total
            agent["cost"] += cost
            if record.get("model"):
                agent["models"].add(str(record["model"]))

            task = tasks.setdefault(task_id, {
                "task_id": task_id,
                "title": "",
                "models": set(),
                "last_ts": "",
                "agents": {name: {"prompt_tokens": 0, "completion_tokens": 0,
                                  "total_tokens": 0, "cost": 0.0} for name in ROLES},
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "cost": 0.0,
            })
            if record.get("title"):
                task["title"] = str(record["title"])
            if record.get("model"):
                task["models"].add(str(record["model"]))
            task["last_ts"] = max(str(task["last_ts"]), str(record.get("ts") or ""))
            task_agent = task["agents"][role]
            task_agent["prompt_tokens"] += prompt
            task_agent["completion_tokens"] += completion
            task_agent["total_tokens"] += total
            task_agent["cost"] += cost
            task["prompt_tokens"] += prompt
            task["completion_tokens"] += completion
            task["total_tokens"] += total
            task["cost"] += cost
            calls += 1

        task_list = []
        for task in tasks.values():
            task["models"] = sorted(task["models"])
            fast = task["agents"]["fast"]
            smart = task["agents"]["smart"]
            if prices.has_smart():
                baseline = (
                    task["agents"]["judge"]["cost"]
                    + prices.cost("smart", fast["prompt_tokens"], fast["completion_tokens"])
                    + prices.cost("smart", smart["prompt_tokens"], smart["completion_tokens"])
                )
                task["baseline_cost"] = baseline
                task["savings"] = baseline - task["cost"]
            else:
                task["baseline_cost"] = None
                task["savings"] = None
            task_list.append(task)
        task_list.sort(key=lambda item: item["last_ts"], reverse=True)

        total_cost = sum(agent["cost"] for agent in agents.values())
        for agent in agents.values():
            agent["models"] = sorted(agent["models"])
        totals = {
            "prompt_tokens": sum(agent["prompt_tokens"] for agent in agents.values()),
            "completion_tokens": sum(agent["completion_tokens"] for agent in agents.values()),
            "total_tokens": sum(agent["total_tokens"] for agent in agents.values()),
            "cost": total_cost,
        }
        baseline = None
        savings = None
        savings_ratio = None
        if prices.has_smart():
            fast = agents["fast"]
            smart = agents["smart"]
            baseline = (
                agents["judge"]["cost"]
                + prices.cost("smart", fast["prompt_tokens"], fast["completion_tokens"])
                + prices.cost("smart", smart["prompt_tokens"], smart["completion_tokens"])
            )
            savings = baseline - total_cost
            savings_ratio = savings / baseline if baseline > 0 else 0.0

        return {
            "calls": calls,
            "tasks": len(task_list),
            "skipped": skipped,
            "currency": prices.currency,
            "priced": prices.has_any(),
            "baseline_available": prices.has_smart(),
            "agents": agents,
            "totals": totals,
            "offloaded_tokens": agents["fast"]["total_tokens"],
            "baseline_cost": baseline,
            "savings": savings,
            "savings_ratio": savings_ratio,
            "task_list": task_list,
        }


def render_summary(summary: dict[str, Any], limit: int = 10) -> str:
    if not summary["calls"]:
        return "暂无 Token 用量记录。启用模型后端并处理至少一个事件后再试。"

    currency = summary["currency"]
    priced = summary["priced"]
    lines = [
        "== Token 用量 ==",
        "调用 %d 次 · 任务 %d 个 · %s" % (
            summary["calls"], summary["tasks"],
            "计价 " + currency if priced else "未配置价格",
        ),
        "",
        "agent   calls    prompt  completion     total  cost",
    ]
    for role in ROLES:
        agent = summary["agents"][role]
        lines.append(
            "%-6s %5d %9s %11s %9s  %s" % (
                role,
                agent["calls"],
                f"{agent['prompt_tokens']:,}",
                f"{agent['completion_tokens']:,}",
                f"{agent['total_tokens']:,}",
                f"{agent['cost']:.6f}" if priced else "—",
            )
        )
    totals = summary["totals"]
    lines.append(
        "%-6s %5d %9s %11s %9s  %s" % (
            "合计",
            summary["calls"],
            f"{totals['prompt_tokens']:,}",
            f"{totals['completion_tokens']:,}",
            f"{totals['total_tokens']:,}",
            f"{totals['cost']:.6f}" if priced else "—",
        )
    )
    models = [
        "%s=%s" % (role, ", ".join(summary["agents"][role]["models"]) or "?")
        for role in ROLES
        if summary["agents"][role]["calls"]
    ]
    if models:
        lines.append("模型: " + " ｜ ".join(models))

    task_list = summary["task_list"]
    if task_list:
        shown = task_list[:limit] if limit > 0 else task_list
        lines += ["", "按任务（最近 %d 个）" % len(shown)]
        for task in shown:
            short_id = task["task_id"][:12] + "…" if len(task["task_id"]) > 12 else task["task_id"]
            lines.append("- %s  %s" % (short_id, task.get("title") or "（无标题）"))
            parts = []
            for role in ROLES:
                tokens = task["agents"][role]["total_tokens"]
                if tokens:
                    parts.append("%s %s" % (role, f"{tokens:,}"))
            if not parts:
                parts.append("无 token 记录")
            line = "  " + " · ".join(parts) + " · 合计 %s" % f"{task['total_tokens']:,}"
            if priced:
                line += " · 成本 %.6f" % task["cost"]
                if task.get("savings") is not None:
                    line += " · 全 smart %.6f · 省 %.6f" % (
                        task["baseline_cost"], task["savings"])
            lines.append(line)

    lines.append("")
    if not priced:
        lines.append(
            "仅统计 token。设置 PRICE_JUDGE_INPUT、PRICE_FAST_INPUT、PRICE_SMART_INPUT "
            "等（每 100 万 token）后显示成本。"
        )
    elif summary["baseline_available"]:
        lines.append(
            "实际成本 %.6f %s · 轻量档承接 %s tokens · 全 smart 估算 %.6f %s · "
            "估算节省 %.6f %s（%.1f%%）" % (
                totals["cost"], currency,
                f"{summary['offloaded_tokens']:,}",
                summary["baseline_cost"], currency,
                summary["savings"], currency,
                (summary["savings_ratio"] or 0.0) * 100,
            )
        )
    else:
        lines.append(
            "实际成本 %.6f %s · 未配置 smart 价格，无法估算路由节省。" % (
                totals["cost"], currency)
        )
    return "\n".join(lines)
