"""Incident ledger: record what broke, its impact and the fix plan; resolve on confirm.

Ported from the butler's ``incidents.py``. Same lifecycle: ``open`` (待确认) →
``confirmed`` (已确认) → ``resolved`` (已解决), with de-duplication by ``key`` and an
alert cooldown so a flapping check does not spam.
"""

from __future__ import annotations

import logging
from typing import Callable

from .paths import Paths
from .store import (
    file_lock,
    human_age,
    month_dir,
    new_id,
    now_ts,
    read_json,
    shorten,
    ts_str,
    write_json,
)

log = logging.getLogger(__name__)

STATUS_LABELS = {"open": "待确认", "confirmed": "已确认", "resolved": "已解决"}

# Called with (title, text) for a newly raised or re-alerted incident.
AlertHook = Callable[[dict, str, str], None]


class Incidents:
    def __init__(self, paths: Paths) -> None:
        self._paths = paths

    def _load(self) -> dict:
        data = read_json(self._paths.incident_state, None)
        if not isinstance(data, dict) or "items" not in data:
            data = {"items": {}}
        return data

    def _save(self, data: dict) -> None:
        write_json(self._paths.incident_state, data)

    def _lock(self):
        return file_lock(self._paths.lock("incidents"))

    @staticmethod
    def _find(data: dict, ident: str):
        if ident in data["items"]:
            return ident, data["items"][ident]
        for key, item in data["items"].items():
            if item.get("id") == ident:
                return key, item
        return None, None

    def _render(self, item: dict) -> str:
        lines = [
            "# %s %s" % (item["id"], item["title"]),
            "",
            "- 状态: %s" % item["status_label"],
            "- 级别: %s" % item.get("level", "中"),
            "- 触发键: `%s`" % item["key"],
            "- 首次发现: %s" % ts_str(item["first_seen_ts"]),
            "- 最近发现: %s" % ts_str(item["last_seen_ts"]),
            "- 累计次数: %d" % item["count"],
            "",
            "## 现象",
            "",
            item["symptom"].strip(),
            "",
            "## 影响",
            "",
            item["impact"].strip(),
            "",
            "## 建议修复方案",
            "",
            item["fix_plan"].strip(),
            "",
            "## 处理记录",
            "",
        ]
        for entry in item.get("log") or []:
            lines.append("- %s" % entry)
        lines.append("")
        return "\n".join(lines)

    def _write_file(self, item: dict) -> None:
        path = month_dir(self._paths.incidents) / (item["id"] + ".md")
        path.write_text(self._render(item), encoding="utf-8")

    def raise_incident(self, key: str, title: str, symptom: str, impact: str,
                       fix_plan: str, level: str = "中", notify: bool = True,
                       cooldown_minutes: int = 60,
                       alert: AlertHook | None = None) -> tuple[str, bool]:
        """Record an incident. Returns (incident id, whether an alert was emitted)."""
        with self._lock():
            data = self._load()
            item = data["items"].get(key)
            now = now_ts()
            if item and item.get("status") == "open":
                item["count"] = int(item.get("count", 0)) + 1
                item["last_seen_ts"] = now
                item["title"] = title
                item["symptom"] = symptom
                item["impact"] = impact
                item["fix_plan"] = fix_plan
                should_alert = notify and (now - float(item.get("last_alert_ts") or 0)) >= cooldown_minutes * 60
                if should_alert:
                    item["last_alert_ts"] = now
                    item["log"].append("%s 再次触发（第 %d 次），重新推送告警" % (ts_str(), item["count"]))
                self._write_file(item)
                self._save(data)
                inc_id, alerted = item["id"], should_alert
            else:
                inc_id = new_id("INC")
                item = {
                    "id": inc_id,
                    "key": key,
                    "title": title,
                    "level": level,
                    "status": "open",
                    "status_label": STATUS_LABELS["open"],
                    "symptom": symptom,
                    "impact": impact,
                    "fix_plan": fix_plan,
                    "count": 1,
                    "first_seen_ts": now,
                    "last_seen_ts": now,
                    "last_alert_ts": now if notify else 0,
                    "log": ["%s 自动发现，已上报等待确认" % ts_str()],
                }
                data["items"][key] = item
                self._write_file(item)
                self._save(data)
                alerted = notify

        if alerted and alert:
            text = "\n".join([
                "Agent Hub 发现异常，需要你确认后再动手修复。",
                "",
                "编号: %s" % inc_id,
                "级别: %s" % level,
                "现象: %s" % shorten(symptom, 300),
                "影响: %s" % shorten(impact, 200),
                "",
                "建议修复方案:",
                fix_plan.strip(),
                "",
                "确认方式: 回复「确认 %s」；如暂不处理回复「忽略 %s」。" % (inc_id, inc_id),
            ])
            alert(item, "【异常待确认】%s" % title, text)
        return inc_id, alerted

    def resolve_key(self, key: str, note: str = "", by: str = "Agent Hub") -> str | None:
        with self._lock():
            data = self._load()
            item = data["items"].get(key)
            if not item or item.get("status") == "resolved":
                return None
            item["status"] = "resolved"
            item["status_label"] = STATUS_LABELS["resolved"]
            item["resolved_ts"] = now_ts()
            item["log"].append("%s %s：%s" % (ts_str(), by, note or "已恢复"))
            self._write_file(item)
            self._save(data)
        return item["id"]

    def _update(self, ident: str, status: str, note: str, by: str) -> str:
        with self._lock():
            data = self._load()
            _key, item = self._find(data, ident)
            if not item:
                raise KeyError("未找到异常: %s" % ident)
            item["status"] = status
            item["status_label"] = STATUS_LABELS[status]
            item["log"].append("%s %s：%s" % (ts_str(), by, note))
            if status == "resolved":
                item["resolved_ts"] = now_ts()
            self._write_file(item)
            self._save(data)
        return "%s %s：%s" % (item["id"], STATUS_LABELS[status], note)

    def ack(self, ident: str, by: str = "用户") -> str:
        return self._update(ident, "confirmed", "已确认，等待执行修复", by)

    def resolve(self, ident: str, note: str = "", by: str = "用户") -> str:
        return self._update(ident, "resolved", note or "已处理", by)

    def list_open(self) -> list[dict]:
        return [v for v in self._load()["items"].values() if v.get("status") == "open"]

    def render_list(self) -> str:
        items = [v for v in self._load()["items"].values() if v.get("status") != "resolved"]
        if not items:
            return "没有未解决的异常。"
        lines = []
        for item in sorted(items, key=lambda x: x["first_seen_ts"]):
            lines.append("%s [%s] %s（已持续 %s，触发 %d 次）" % (
                item["id"], item["status_label"], item["title"],
                human_age(now_ts() - item["first_seen_ts"]), item["count"],
            ))
        return "\n".join(lines)

    def render_show(self, ident: str) -> str:
        _key, item = self._find(self._load(), ident)
        if not item:
            raise KeyError("未找到异常: %s" % ident)
        return self._render(item)
