"""Seed a realistic management state for demos, screenshots and talks.

The default ``docker compose`` demo routes a rule-judged event through an echo
worker, so the management dashboard stays empty. This module fills the board,
report registry, outbox and incident ledger through the same public ``Hub`` API
used in production, then prints the commands that show each view.

Run inside the compose stack (state lives in the shared volume)::

    docker compose exec fast python -m bench.seed_demo
    docker compose exec fast python -m agent_hub.cli status

Or locally against a throwaway directory::

    python -m bench.seed_demo --state-dir .state-demo --reset
    STATE_DIR=.state-demo python -m agent_hub.cli status
"""

from __future__ import annotations

import argparse
import os
import shutil
from typing import Any

from agent_hub.config import Settings, load_settings
from agent_hub.management import Hub
from agent_hub.management.store import now_ts, read_json, ts_str, write_json


def _report(report_id: str, ai: str, title: str, summary: str, task_id: str | None,
            options: list[dict], *, status: str = "awaiting_decision",
            age_seconds: int = 600, decision: dict | None = None) -> dict:
    received_ts = now_ts() - age_seconds
    record: dict[str, Any] = {
        "report_id": report_id,
        "ai": ai,
        "title": title,
        "summary": summary,
        "kind": "solution",
        "task_id": task_id,
        "received_at": ts_str(received_ts),
        "received_ts": received_ts,
        "options": options,
        "snapshot": "inbox/processed/%s.json" % report_id,
        "status": status,
    }
    if decision:
        record["decision"] = decision
    return record


def _option(ident: str, title: str, desc: str, risk: str) -> dict:
    return {"id": ident, "title": title, "desc": desc, "risk": risk}


def _add_task(hub: Hub, *, source: str, event_id: str, title: str, body: str,
              priority: str, action: str, kind: str, url: str = "") -> dict:
    task = {
        "task_id": "task-%s" % event_id,
        "event": {
            "source": source,
            "kind": "merge_request" if source == "gitlab" else "email",
            "event_id": event_id,
            "title": title,
            "body": body,
            "url": url,
        },
        "verdict": {"priority": {"P0": "urgent", "P1": "high"}.get(priority, "normal")},
    }
    result = {
        "needs_human": True,
        "title": title,
        "action": action,
        "kind": kind,
        "priority": priority,
    }
    card = hub.record_task_result(task, result)
    if card is None:
        raise RuntimeError("task was not accepted by the board: %s" % title)
    return card


def _move_outbox(hub: Hub, msg_id: str, target: str, **fields) -> None:
    """Move a queued message to sent/ or failed/ and stamp the given fields."""
    pending = hub.paths.outbox_pending / (msg_id + ".json")
    item = read_json(pending) or {}
    item.update(fields)
    write_json(getattr(hub.paths, "outbox_" + target) / (msg_id + ".json"), item)
    pending.unlink(missing_ok=True)


def seed(settings: Settings, reset: bool = False) -> dict:
    if reset and settings.management_dir.exists():
        shutil.rmtree(settings.management_dir)
    hub = Hub(settings)

    migration = _add_task(
        hub,
        source="gitlab",
        event_id="8f31c2d4-6a10-4e7c-9b2a-demo00000001",
        title="Review migration for billing schema",
        body="拆分 invoices 表并新增 tenant_id，涉及历史数据回填。",
        priority="P1",
        action="评审迁移脚本与回滚方案",
        kind="数据库迁移",
        url="https://gitlab.example.com/platform/billing/-/merge_requests/184",
    )
    outage = _add_task(
        hub,
        source="gitlab",
        event_id="1b7e49a0-3c55-4f18-8d61-demo00000002",
        title="Production 500s after deploy 2026.12.07",
        body="checkout 服务错误率 12%，回滚窗口 30 分钟。",
        priority="P0",
        action="确认是否回滚并定位根因",
        kind="线上故障",
        url="https://gitlab.example.com/platform/checkout/-/issues/912",
    )
    docs = _add_task(
        hub,
        source="email",
        event_id="5d2a7c11-9e03-4b6f-a0c4-demo00000003",
        title="Correct spelling in deployment guide",
        body="deployment.md 第 42 行拼写错误。",
        priority="P2",
        action="改完直接合并",
        kind="文档",
    )

    migration_options = [
        _option("A", "分批回填 + 双写", "先加列双写，回填完成后切读，可随时回滚。", "低"),
        _option("B", "停机窗口全量迁移", "窗口 20 分钟，脚本一次性完成。", "中"),
    ]
    outage_options = [
        _option("A", "立即回滚上一版本", "先恢复服务，再离线排查迁移脚本。", "低"),
        _option("B", "保留现场并限流", "仅放行 20% 流量，等待根因定位。", "高"),
    ]

    reports = [
        _report(
            "RPT-20261207-0910-A1B2C3", "claude@ws-01",
            "迁移评审：建议分批回填", "双写方案改动小，回滚路径清晰。",
            migration["id"], migration_options, age_seconds=1320,
        ),
        _report(
            "RPT-20261207-0912-D4E5F6", "opencode@ws-02",
            "迁移评审：停机窗口更简单", "历史数据量不大，停机全量迁移更省事。",
            migration["id"], migration_options, age_seconds=1140,
        ),
        _report(
            "RPT-20261207-0935-77A0B1", "claude@ws-01",
            "故障处置：建议先回滚", "错误率持续上升，先回滚止损，再做根因分析。",
            outage["id"], outage_options, age_seconds=420,
        ),
        _report(
            "RPT-20261203-1402-C0FFEE", "codex@ws-03",
            "上周索引优化方案（已采用）", "覆盖索引将查询从 1.8s 降到 90ms。",
            None,
            [_option("A", "新增联合索引", "tenant_id, created_at 联合索引。", "低")],
            status="decided", age_seconds=4 * 86400,
            decision={
                "result": "adopted", "choice": "A", "label": "A. 新增联合索引",
                "note": "压测通过", "by": "用户", "at": ts_str(now_ts() - 3 * 86400),
                "at_ts": now_ts() - 3 * 86400,
                "record": "decisions/adopted/RPT-20261203-1402-C0FFEE-A.md",
                "backup_records": [],
            },
        ),
        _report(
            "RPT-20261205-1020-BEEF01", "opencode@ws-02",
            "缓存预热方案（已否决）", "需要额外 8G 内存，当前规格不支持。",
            None,
            [_option("A", "启动时全量预热", "增加启动耗时。", "中")],
            status="decided", age_seconds=2 * 86400,
            decision={
                "result": "rejected", "choice": "NONE", "label": "废案",
                "note": "内存成本过高", "by": "用户", "at": ts_str(now_ts() - 86400),
                "at_ts": now_ts() - 86400,
                "record": "decisions/rejected/RPT-20261205-1020-BEEF01.md",
            },
        ),
    ]
    for record in reports:
        hub.reports.register(record)

    hub.board.attach_plan(migration["id"], reports[0])
    hub.board.attach_plan(migration["id"], reports[1])
    hub.board.attach_plan(outage["id"], reports[2])
    hub.board.flush()

    outbox = [
        ("【待决策】迁移评审：建议分批回填", "RPT-20261207-0910-A1B2C3", "pending", {}),
        ("【待决策】故障处置：建议先回滚", "RPT-20261207-0935-77A0B1", "pending", {}),
        ("【决策已记录】上周索引优化方案", "RPT-20261203-1402-C0FFEE", "sent",
         {"attempts": 1, "sent_at": ts_str(now_ts() - 3 * 86400),
          "results": {"email": {"ok": True, "detail": "邮件已发送"}}}),
        ("【异常恢复】RabbitMQ 连接抖动", "INC-20261206-0001", "sent",
         {"attempts": 1, "sent_at": ts_str(now_ts() - 86400),
          "results": {"email": {"ok": True, "detail": "邮件已发送"}}}),
    ]
    for title, ref, target, fields in outbox:
        msg_id = hub.outbox.enqueue(title, "关联记录：%s" % ref, kind="notice",
                                    report_ids=[])
        if target != "pending":
            _move_outbox(hub, msg_id, target, **fields)

    open_id, _ = hub.incidents.raise_incident(
        "smart-worker-retry",
        "复杂 Worker 重投后重复处理",
        "RabbitMQ 重投导致同一 task_id 被处理两次，第二次覆盖了第一次的摘要。",
        "任务板出现重复汇报，人工需要手动合并。",
        "1. Worker 以 task_id 做幂等键；\n2. 消费成功后再 ACK；\n3. 增加重复处理指标。",
        level="中", notify=False,
    )
    resolved_id, _ = hub.incidents.raise_incident(
        "amqp-reconnect",
        "RabbitMQ 连接抖动",
        "发布确认超时 3 次，自动重连后恢复。",
        "短时消息积压，无数据丢失。",
        "保持发布重试与死信告警。",
        level="低", notify=False,
    )
    hub.incidents.resolve(resolved_id, "网络恢复，重连成功", by="巡检")

    write_json(hub.paths.root / "patrol.json", {
        "last_run": ts_str(now_ts() - 90),
        "last_run_ts": now_ts() - 90,
        "last_ok": True,
        "last_stats": {"outbox": {"sent": 2}, "outbox_pending": 2},
        "runs": 42,
    })
    hub.heartbeat()

    return {
        "tasks": [migration["id"], outage["id"], docs["id"]],
        "reports": [record["report_id"] for record in reports],
        "incidents": [open_id, resolved_id],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seed the Agent Hub management dashboard")
    parser.add_argument("--state-dir", default=os.environ.get("STATE_DIR", ".state-demo"),
                        help="STATE_DIR to write (default: $STATE_DIR or .state-demo)")
    parser.add_argument("--reset", action="store_true", help="remove existing management state first")
    args = parser.parse_args(argv)

    os.environ["STATE_DIR"] = args.state_dir
    settings = load_settings()
    settings = Settings(**{**settings.__dict__, "push_channels": (), "push_email_enabled": False})

    created = seed(settings, reset=args.reset)
    print("已写入演示状态: %s" % settings.management_dir)
    print("任务: %s" % ", ".join(created["tasks"]))
    print("汇报: %s" % ", ".join(created["reports"]))
    print("异常: %s" % ", ".join(created["incidents"]))
    print()
    print("查看大盘:  STATE_DIR=%s python -m agent_hub.cli status" % args.state_dir)
    print("任务板:    STATE_DIR=%s python -m agent_hub.cli board list" % args.state_dir)
    print("异常台账:  STATE_DIR=%s python -m agent_hub.cli incidents list" % args.state_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
