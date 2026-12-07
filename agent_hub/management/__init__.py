"""Management layer: the butler's task board / decisions / push queue / incidents.

Management services handle worker handoffs after routing:

    event ──▶ normalize ──▶ dispatch ──▶ decide ──▶ worker
                                            │
                                            └─▶ Hub (this package)
                                                   ├─ board     任务板
                                                   ├─ reports   汇报与决策
                                                   ├─ outbox    推送队列
                                                   ├─ incidents 异常台账
                                                   └─ patrol    巡检

The pipeline decides *what* a piece of work is; the management layer decides
*who must act on it, and whether the human has been told*.
"""

from __future__ import annotations

import logging
from typing import Any

from ..config import Settings
from ..usage import PriceBook, UsageLedger
from .board import TaskBoard
from .incidents import Incidents
from .notify import Notifier
from .outbox import Outbox
from .patrol import Patrol
from .paths import Paths, build_paths
from .reports import DecisionError, Reports
from .store import now_ts, ts_str

log = logging.getLogger(__name__)

__all__ = [
    "Hub",
    "Paths",
    "build_paths",
    "TaskBoard",
    "Reports",
    "Outbox",
    "Notifier",
    "Incidents",
    "Patrol",
    "DecisionError",
]


class Hub:
    """Assemble the management components against one state root."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.paths = build_paths(settings.management_dir)
        self.notifier = Notifier(settings)
        self.board = TaskBoard(self.paths)
        self.reports = Reports(self.paths)
        self.outbox = Outbox(self.paths, settings, self.notifier)
        self.incidents = Incidents(self.paths)
        self.patrol = Patrol(self.paths, settings, self.outbox, self.incidents)
        self.usage = UsageLedger(settings.state_dir / "usage.jsonl")

    # -- intake from the pipeline -------------------------------------------
    def record_task_result(self, task: dict[str, Any], result: dict[str, Any]) -> dict[str, Any] | None:
        """Turn a finished pipeline task into a board card plus a report record.

        A worker that returns ``{"needs_human": True, ...}`` produces an open card
        and a pending decision; otherwise the result is just an audit note.
        """
        event = task.get("event") or {}
        verdict = task.get("verdict") or {}
        ref = "%s:%s" % (event.get("source") or "task", event.get("event_id") or task.get("task_id"))
        if not result.get("needs_human"):
            return None

        priority = result.get("priority") or {"urgent": "P0", "high": "P1"}.get(
            verdict.get("priority") or "", "P2")
        card = self.board.upsert_event({
            "task_ref": ref,
            "source": event.get("source") or "",
            "kind": result.get("kind") or "任务",
            "title": result.get("title") or event.get("title") or "未命名任务",
            "priority": priority,
            "url": event.get("url") or "",
            "snippet": event.get("body") or "",
            "action_hint": result.get("action") or "查看并处理",
            "display_id": result.get("display_id"),
        })
        self.board.flush()
        return card

    # -- operator actions ----------------------------------------------------
    def adopt(self, ident: str, choice: str | None, note: str = "", by: str = "用户") -> dict:
        outcome = self.reports.adopt(ident, choice, note, by, board=self.board)
        self.outbox.enqueue(
            "【决策已记录】" + str(outcome.get("title") or ident)[:30],
            outcome["text"], kind="decision", report_ids=[ident],
        )
        return outcome

    def reject(self, ident: str, note: str = "", by: str = "用户") -> dict:
        outcome = self.reports.reject(ident, note, by, board=self.board)
        self.outbox.enqueue(
            "【决策已记录】" + str(outcome.get("title") or ident)[:30],
            outcome["text"], kind="decision", report_ids=[ident],
        )
        return outcome

    def heartbeat(self) -> None:
        """Let a consumer prove it is alive, for the patrol's staleness check."""
        from .store import write_json

        write_json(self.paths.root / "consumer-heartbeat.json",
                   {"ts": now_ts(), "at": ts_str()})

    # -- status ---------------------------------------------------------------
    def status(self) -> str:
        reports = self.reports.all()
        awaiting = [r for r in reports.values() if r.get("status") == "awaiting_decision"]
        board = self.board.counts()
        outbox = self.outbox.stats()
        open_incidents = self.incidents.list_open()
        patrol_state = self.patrol._state("patrol", {}) or {}
        usage = self.usage.summary(PriceBook.from_settings(self.settings))

        lines = [
            "== Agent Hub 管理大盘 ==",
            "汇报总数: %d ｜ 待决策: %d" % (len(reports), len(awaiting)),
            "任务板: 未完成 %d ｜ 已收方案 %d" % (board["open"], board["plans"]),
            "推送队列: 待发 %d ｜ 已发 %d ｜ 放弃 %d" % (
                outbox["pending"], outbox["sent"], outbox["failed"]),
            "未解决异常: %d 起" % len(open_incidents),
        ]
        if usage["calls"]:
            agents = usage["agents"]
            line = "Token: 合计 %s（judge %s ｜ fast %s ｜ smart %s）" % (
                f"{usage['totals']['total_tokens']:,}",
                f"{agents['judge']['total_tokens']:,}",
                f"{agents['fast']['total_tokens']:,}",
                f"{agents['smart']['total_tokens']:,}",
            )
            if usage["priced"]:
                line += " ｜ 成本 %.6f %s" % (
                    usage["totals"]["cost"], usage["currency"])
            lines.append(line)
            if usage["baseline_available"]:
                lines.append("估算节省: %.6f %s（全部走 smart 对照）" % (
                    usage["savings"], usage["currency"]))
        if patrol_state.get("last_run"):
            from .store import human_age

            age = now_ts() - float(patrol_state.get("last_run_ts") or now_ts())
            lines.append("最近巡检: %s（%s前）" % (patrol_state["last_run"], human_age(age)))

        tasks = self.board.open_tasks()
        if tasks:
            lines += ["", "== 任务板 =="]
            for task in tasks[:8]:
                lines.append("- %s [%s] %s（%d 份方案）" % (
                    task.get("id"), task.get("priority"),
                    TaskBoard.display_title(task)[:50], len(task.get("plans") or [])))
            lines.append("  完整清单: tasks/open.md")

        if open_incidents:
            lines += ["", "== 未解决异常 =="]
            for item in sorted(open_incidents, key=lambda x: x["first_seen_ts"]):
                lines.append("- %s [%s] %s：%s" % (
                    item["id"], item["status_label"], item["title"],
                    item.get("symptom", "").replace("\n", " ")[:80]))
        return "\n".join(lines)
