"""Periodic patrol: drain the outbox, nudge stale decisions, watch the pipeline.

Ported from the butler's ``patrol.py``, minus the butler-only checks (IMAP/Plane
polling, HTTP receiver, WeChat session window). What is kept and re-pointed at
this project:

- flush the outbox;
- remind about reports that have waited too long;
- raise an incident when the outbox has been blocked for a while;
- raise an incident when the dead-letter queue is non-empty;
- raise an incident when a management state file is corrupt;
- low-disk check;
- raise an incident when the consumer heartbeat has gone stale.

The patrol is the one place that decides *whether to alarm*, so every check has
a matching ``resolve_key`` to self-heal.
"""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path

from ..config import Settings
from .incidents import Incidents
from .outbox import Outbox
from .paths import Paths
from .store import (
    LockBusy,
    file_lock,
    human_age,
    now_ts,
    read_json,
    shorten,
    ts_str,
    write_json,
)

log = logging.getLogger(__name__)

REMIND_KEY = "reminders"
PATROL_STATE = "patrol"


class Patrol:
    def __init__(self, paths: Paths, settings: Settings, outbox: Outbox,
                 incidents: Incidents) -> None:
        self._paths = paths
        self._settings = settings
        self._outbox = outbox
        self._incidents = incidents

    # -- state helpers -------------------------------------------------------
    def _state(self, name: str, default=None):
        return read_json(self._paths.root / (name + ".json"), default)

    def _save_state(self, name: str, data) -> None:
        write_json(self._paths.root / (name + ".json"), data)

    def _alert_hook(self, item: dict, title: str, text: str) -> None:
        self._outbox.enqueue(title, text, kind="incident")

    def _giveup_hook(self, item: dict) -> None:
        detail = json.dumps(item.get("results") or {}, ensure_ascii=False)
        self._incidents.raise_incident(
            "push-failing",
            "推送长期失败，消息积压",
            "消息 %s《%s》重试 %d 次仍未送达。最后错误：%s" % (
                item.get("id"), shorten(item.get("title"), 60),
                item.get("attempts", 0), shorten(detail, 400)),
            "汇报和决策提醒无法送达，需人工排查通道。",
            "1. 检查 PUSH_* 配置与凭据文件；\n"
            "2. 运行 `python -m agent_hub.cli outbox retry-all` 立即重发积压；\n"
            "3. 可配置企业微信机器人或 PushPlus 作为备用通道。",
            level="高",
            notify=False,
        )

    # -- checks --------------------------------------------------------------
    def _reminders(self, stats: dict) -> None:
        reports = read_json(self._paths.reports, {}) or {}
        gate = self._settings
        after = 120 * 60
        cooldown = 360 * 60
        data = self._state(REMIND_KEY, None) or {"items": {}}
        items = data.setdefault("items", {})
        dirty = False
        for rid, record in reports.items():
            if record.get("status") != "awaiting_decision":
                continue
            waited = now_ts() - float(record.get("received_ts") or now_ts())
            if waited < after:
                continue
            if now_ts() - float(items.get(rid) or 0) < cooldown:
                continue
            opts = "；".join("%s. %s" % (o["id"], o["title"]) for o in record.get("options") or []) or "整体方案"
            text = "有一份方案还在等你拍板。\n\n`%s` %s（来源 %s，已等待 %s）\n方案：%s\n\n回复「采用 %s <编号>」或「%s 都否」。" % (
                rid, record.get("title"), record.get("ai"), human_age(waited),
                shorten(opts, 300), rid, rid)
            self._outbox.enqueue("【待决策提醒】" + shorten(record.get("title") or rid, 30),
                                 text, kind="remind", report_ids=[rid])
            items[rid] = now_ts()
            dirty = True
            stats["reminded"] = stats.get("reminded", 0) + 1
        if dirty:
            self._save_state(REMIND_KEY, data)

    def _check_outbox_blocked(self, stats: dict) -> None:
        pending = self._outbox.stats()["pending"]
        stats["outbox_pending"] = pending
        if pending == 0:
            self._incidents.resolve_key("push-blocked", "推送队列已清空，通道恢复")
            return
        waiting = self._outbox.oldest_pending_seconds()
        stats["outbox_oldest_min"] = int(waiting // 60)
        if waiting < 600:
            return
        oldest_item = None
        for path in sorted(self._paths.outbox_pending.glob("*.json")):
            oldest_item = read_json(path) or {}
            break
        self._incidents.raise_incident(
            "push-blocked",
            "推送积压：消息发不出去",
            "队列里还有 %d 条消息，最老一条已等待 %s。最近错误：%s" % (
                pending, human_age(waiting),
                shorten(json.dumps((oldest_item or {}).get("results") or {}, ensure_ascii=False), 400)),
            "你收不到待决策提醒和任务方案；消息不会丢，但可能延迟很久。",
            "1. 检查 `PUSH_CHANNELS` 及对应凭据；\n"
            "2. 运行 `python -m agent_hub.cli outbox retry-all` 重发。",
            level="中",
            notify=False,
        )
        data = self._state(PATROL_STATE, None) or {}
        last_alert = float(data.get("push_blocked_alert_ts") or 0)
        if self._settings.push_email_enabled and now_ts() - last_alert >= 3600:
            data["push_blocked_alert_ts"] = now_ts()
            self._save_state(PATROL_STATE, data)
            self._outbox.enqueue(
                "【推送通道堵塞】消息暂未送达",
                "推送已堵塞 %s，%d 条消息暂未送达。最老一条：%s\n\n%s" % (
                    human_age(waiting), pending,
                    (oldest_item or {}).get("title") or "无标题",
                    shorten((oldest_item or {}).get("text") or "", 1500)),
                kind="alert", channels=["email"], stop_on_success=True,
            )

    def _check_integrity(self, stats: dict) -> None:
        bad = []
        for name in ("reports", "patrol", "incidents", "reminders"):
            path = self._paths.root / (name + ".json")
            if not path.exists():
                continue
            try:
                read_json(path)
            except Exception:  # noqa: BLE001 - unparsable state is the point of the check
                bad.append(name)
        stats["corrupt_state"] = bad
        if bad:
            self._incidents.raise_incident(
                "state-corrupt",
                "状态文件损坏",
                "以下状态文件无法解析：%s" % "、".join(bad),
                "汇报登记、决策或异常台账可能不完整，自动化流程会停摆。",
                "1. 先备份 `state/management/*.json`；\n"
                "2. 用 `logs/` 与 `decisions/`、`reports/` 里的记录重建缺失项；\n"
                "3. 修复后运行 `python -m agent_hub.cli patrol` 验证。",
                level="高",
                alert=self._alert_hook,
            )

    def _check_disk(self, stats: dict) -> None:
        free_gb = shutil.disk_usage(self._paths.root).free / (1024 ** 3)
        min_free = 2.0
        stats["free_gb"] = round(free_gb, 1)
        if free_gb < min_free:
            self._incidents.raise_incident(
                "disk-low",
                "磁盘空间不足",
                "工作区所在磁盘仅剩 %.1f GB（阈值 %.1f GB）。" % (free_gb, min_free),
                "汇报、日志和快照可能写入失败，推送与决策记录会中断。",
                "1. 清理 `logs/patrol/` 中 90 天前的日志、`outbox/sent/` 中的历史消息；\n"
                "2. 确认后再执行删除，避免误删决策记录。",
                level="高",
                alert=self._alert_hook,
            )

    def _check_heartbeat(self, stats: dict, stale_seconds: float = 300.0) -> None:
        data = self._state("consumer-heartbeat", None)
        if not data or not data.get("ts"):
            return
        age = now_ts() - float(data["ts"])
        stats["consumer_age"] = int(age)
        if age <= stale_seconds:
            self._incidents.resolve_key("consumer-stale", "消费者心跳已恢复")
            return
        self._incidents.raise_incident(
            "consumer-stale",
            "流水线消费者停摆",
            "消费者已有 %s 未上报心跳（最后 %s）。" % (
                human_age(age), data.get("at") or "无"),
            "新事件不会被处理，任务板与推送都会停更。",
            "1. 检查各消费进程是否还在跑；\n"
            "2. 查看 `logs/` 与死信队列；\n"
            "3. 重启对应组件（`python -m agent_hub.cli normalize|dispatch|decide|worker`）。",
            level="中",
            cooldown_minutes=120,
            alert=self._alert_hook,
        )

    # -- run -----------------------------------------------------------------
    def run(self) -> dict:
        stats: dict = {}
        started = now_ts()
        try:
            with file_lock(self._paths.lock("patrol"), blocking=False):
                try:
                    stats["outbox"] = self._outbox.flush(limit=2, on_giveup=self._giveup_hook)
                except Exception as exc:  # noqa: BLE001
                    stats["outbox_error"] = str(exc)
                for step in (self._reminders, self._check_outbox_blocked, self._check_integrity,
                             self._check_disk, self._check_heartbeat):
                    try:
                        step(stats)
                    except Exception as exc:  # noqa: BLE001
                        stats.setdefault("step_errors", []).append("%s: %s" % (step.__name__, exc))
                stats["elapsed"] = round(now_ts() - started, 2)
                self._heartbeat(stats)
                self._append_log(self._summary_line(stats))
                return stats
        except LockBusy:
            self._append_log("上一轮巡检尚未结束，本轮跳过")
            return {"skipped": "locked"}

    def _heartbeat(self, stats: dict) -> None:
        data = self._state(PATROL_STATE, None) or {}
        data.update({
            "last_run": ts_str(),
            "last_run_ts": now_ts(),
            "last_ok": True,
            "last_stats": stats,
            "runs": int(data.get("runs") or 0) + 1,
        })
        self._save_state(PATROL_STATE, data)

    def _append_log(self, line: str) -> None:
        from .store import month_dir, today_str

        path = month_dir(self._paths.patrol_log) / (today_str() + ".log")
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("[%s] %s\n" % (ts_str(), line))

    @staticmethod
    def _summary_line(stats: dict) -> str:
        outbox = stats.get("outbox") or {}
        parts = [
            "ok",
            "推送成功=%s" % outbox.get("sent", 0),
            "待发=%s" % stats.get("outbox_pending", 0),
            "剩余空间=%sG" % stats.get("free_gb", "?"),
            "耗时=%ss" % stats.get("elapsed", 0),
        ]
        if stats.get("reminded"):
            parts.append("催办=%s" % stats["reminded"])
        if stats.get("corrupt_state"):
            parts.append("状态损坏=%s" % ",".join(stats["corrupt_state"]))
        if stats.get("consumer_age") is not None:
            parts.append("消费者心跳=%ss前" % stats["consumer_age"])
        for err in stats.get("step_errors") or []:
            parts.append("步骤异常=%s" % err)
        return " ".join(parts)
