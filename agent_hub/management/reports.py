"""Report registry and decision recording (adopt / reject).

Ported from the butler's ``decide.py`` with the push/enqueue side effects moved
behind injected callbacks, so this module stays pure storage + rendering.
"""

from __future__ import annotations

import json
from pathlib import Path

from .board import TaskBoard
from .paths import Paths
from .store import (
    file_lock,
    human_age,
    month_dir,
    now_ts,
    read_json,
    shorten,
    ts_str,
    write_json,
)

KIND_LABELS = {
    "worklog": "工作汇报",
    "solution": "方案汇报",
    "artifact": "产物汇报",
    "alert": "汇报方告警",
}


class DecisionError(Exception):
    """Raised when a decision cannot be recorded (missing report / already decided)."""


class Reports:
    def __init__(self, paths: Paths) -> None:
        self._paths = paths

    def _load(self) -> dict:
        return read_json(self._paths.reports, {}) or {}

    def _save(self, state: dict) -> None:
        write_json(self._paths.reports, state)

    def _lock(self):
        return file_lock(self._paths.lock("reports"))

    def get(self, ident: str) -> dict | None:
        return self._load().get(ident)

    def all(self) -> dict:
        return self._load()

    def awaiting(self) -> list[dict]:
        records = [r for r in self._load().values() if r.get("status") == "awaiting_decision"]
        return sorted(records, key=lambda r: r.get("received_ts") or 0)

    def register(self, record: dict) -> dict:
        ident = record["report_id"]
        with self._lock():
            state = self._load()
            state[ident] = record
            self._save(state)
        return record

    @staticmethod
    def _resolve_choice(record: dict, choice: str | None) -> dict | None:
        options = record.get("options") or []
        if not options:
            return {"id": "ALL", "title": "整体方案", "desc": "", "risk": ""}
        if not choice:
            return options[0] if len(options) == 1 else None
        for opt in options:
            if str(opt.get("id", "")).upper() == str(choice).strip().upper():
                return opt
        return None

    # -- file writers --------------------------------------------------------
    def _write_adopted(self, record: dict, chosen: dict, note: str, by: str) -> Path:
        path = month_dir(self._paths.adopted) / ("%s-%s.md" % (record["report_id"], chosen["id"]))
        lines = [
            "# 采用：%s → 方案 %s %s" % (record["title"], chosen["id"], chosen["title"]),
            "",
            "- 决策时间: %s" % ts_str(),
            "- 决策人: %s" % by,
            "- 汇报编号: `%s`" % record["report_id"],
            "- 汇报类型: %s" % KIND_LABELS.get(str(record.get("kind")), record.get("kind")),
            "- 汇报来源: %s%s" % (record.get("ai"), (" @ " + record["host"]) if record.get("host") else ""),
            "- 采用方案: **%s. %s**" % (chosen["id"], chosen["title"]),
            "- 结果: 已采用",
        ]
        if chosen.get("desc"):
            lines += ["", "## 方案说明", "", chosen["desc"]]
        if chosen.get("risk"):
            lines += ["", "## 风险提示", "", chosen["risk"]]
        if note:
            lines += ["", "## 决策理由 / 备注", "", note]
        lines += ["", "## 相关文件", "", "- 原始汇报快照: `%s`" % record.get("snapshot")]
        if record.get("processed_file"):
            lines.append("- 原始 JSON: `%s`" % record["processed_file"])
        for att in record.get("attachments") or []:
            if isinstance(att, dict):
                lines.append("- 附件: `%s`" % att.get("path"))
        lines += ["", "## 推送给汇报方的指令", "",
                  "%s：方案 %s 已采用，请按此方案执行；其余方案留作备用。" % (
                      record.get("ai"), chosen["id"]), ""]
        path.write_text("\n".join(lines), encoding="utf-8")
        return path

    def _write_backup(self, record: dict, opt: dict, note: str) -> Path:
        path = month_dir(self._paths.backup) / ("%s-%s.md" % (record["report_id"], opt["id"]))
        lines = [
            "# 备用：%s → 方案 %s %s" % (record["title"], opt["id"], opt["title"]),
            "",
            "- 归档时间: %s" % ts_str(),
            "- 汇报编号: `%s`" % record["report_id"],
            "- 汇报来源: %s%s" % (record.get("ai"), (" @ " + record["host"]) if record.get("host") else ""),
            "- 采用方案: 否（本案未被采用，留作备用）",
        ]
        if opt.get("desc"):
            lines += ["", "## 方案说明", "", opt["desc"]]
        if opt.get("risk"):
            lines += ["", "## 风险提示", "", opt["risk"]]
        if note:
            lines += ["", "## 备注", "", note]
        lines += ["", "原始汇报快照: `%s`" % record.get("snapshot"), ""]
        path.write_text("\n".join(lines), encoding="utf-8")
        return path

    def _write_rejected(self, record: dict, note: str, by: str) -> Path:
        path = month_dir(self._paths.rejected) / ("%s.md" % record["report_id"])
        options = record.get("options") or [{"id": "ALL", "title": "整体方案"}]
        lines = [
            "# 废案：%s" % record["title"],
            "",
            "- 决策时间: %s" % ts_str(),
            "- 决策人: %s" % by,
            "- 汇报编号: `%s`" % record["report_id"],
            "- 汇报类型: %s" % KIND_LABELS.get(str(record.get("kind")), record.get("kind")),
            "- 汇报来源: %s%s" % (record.get("ai"), (" @ " + record["host"]) if record.get("host") else ""),
            "- 结论: 全部方案不采用（废案）",
            "",
            "## 涉及方案",
            "",
        ]
        for opt in options:
            lines.append("- %s. %s" % (opt.get("id"), opt.get("title")))
        if note:
            lines += ["", "## 原因 / 备注", "", note]
        lines += ["", "原始汇报快照: `%s`" % record.get("snapshot"), ""]
        path.write_text("\n".join(lines), encoding="utf-8")
        return path

    # -- decisions -----------------------------------------------------------
    def adopt(self, ident: str, choice: str | None, note: str = "", by: str = "用户",
              board: TaskBoard | None = None) -> dict:
        """Record an adoption. Returns a dict describing what happened."""
        with self._lock():
            state = self._load()
            record = state.get(ident)
            if not record:
                raise DecisionError("未找到汇报: %s" % ident)
            if record.get("status") == "decided":
                raise DecisionError("该汇报已有决策: %s" % (record.get("decision") or {}).get("label"))
            chosen = self._resolve_choice(record, choice)
            if not chosen:
                options = ", ".join(o["id"] for o in record.get("options") or [])
                raise DecisionError("方案编号无效，可选：%s" % options)
            others = [o for o in record.get("options") or [] if o["id"] != chosen["id"]]
            adopted_path = self._write_adopted(record, chosen, note, by)
            backup_paths = [self._write_backup(record, opt, note) for opt in others]
            record["status"] = "decided"
            record["decision"] = {
                "result": "adopted",
                "choice": chosen["id"],
                "label": "%s. %s" % (chosen["id"], chosen["title"]),
                "note": note,
                "by": by,
                "at": ts_str(),
                "at_ts": now_ts(),
                "record": str(adopted_path),
                "backup_records": [str(p) for p in backup_paths],
            }
            state[ident] = record
            self._save(state)
        task = board.close_from_report(ident, "adopted", note, by, record=record) if board else None
        return {
            "report_id": ident,
            "title": record.get("title"),
            "text": "已记录：采用 `%s` 方案 %s. %s。其余 %d 个方案留作备用。" % (
                ident, chosen["id"], chosen["title"], len(others)),
            "record": str(adopted_path),
            "backup_records": [str(p) for p in backup_paths],
            "task": task,
        }

    def reject(self, ident: str, note: str = "", by: str = "用户",
               board: TaskBoard | None = None) -> dict:
        with self._lock():
            state = self._load()
            record = state.get(ident)
            if not record:
                raise DecisionError("未找到汇报: %s" % ident)
            if record.get("status") == "decided":
                raise DecisionError("该汇报已有决策: %s" % (record.get("decision") or {}).get("label"))
            rejected_path = self._write_rejected(record, note, by)
            record["status"] = "decided"
            record["decision"] = {
                "result": "rejected",
                "choice": "NONE",
                "label": "废案",
                "note": note,
                "by": by,
                "at": ts_str(),
                "at_ts": now_ts(),
                "record": str(rejected_path),
            }
            state[ident] = record
            self._save(state)
        task = board.close_from_report(ident, "rejected", note, by, record=record) if board else None
        return {
            "report_id": ident,
            "title": record.get("title"),
            "text": "已记录：`%s` 整体否决，归入废案。" % ident,
            "record": str(rejected_path),
            "task": task,
        }

    # -- CLI-style listing ---------------------------------------------------
    def render_list(self, include_all: bool = False) -> str:
        state = self._load()
        items = [(rid, rec) for rid, rec in state.items()
                 if include_all or rec.get("status") == "awaiting_decision"]
        if not items:
            return "没有待决策的汇报。"
        lines = []
        for rid, rec in sorted(items, key=lambda x: x[1].get("received_ts") or 0):
            waited = human_age(now_ts() - float(rec.get("received_ts") or now_ts()))
            opts = "、".join(o["id"] + "." + o["title"] for o in rec.get("options") or []) or "整体方案"
            lines.append("%s [%s] %s（来源 %s，已等待 %s）\n    方案: %s" % (
                rid, rec.get("status"), rec.get("title"),
                rec.get("ai"), waited, shorten(opts, 160)))
        return "\n".join(lines)

    def render_show(self, ident: str) -> str:
        record = self.get(ident)
        if not record:
            raise DecisionError("未找到汇报: %s" % ident)
        snapshot = Path(record.get("snapshot") or "")
        if snapshot.is_file():
            return snapshot.read_text(encoding="utf-8")
        return json.dumps(record, ensure_ascii=False, indent=2)
