"""Task board: one card per piece of work, plans from several agents attached to it.

Ported from the butler's ``taskboard.py``. The behaviour that matters is preserved:
- one card is keyed by a stable ``ref`` (a Plane key, an MR ``!n``, an event key);
- a card is visible when it is open and either not P3 or already has a plan;
- plans are keyed by ``report_id`` so a re-submission replaces rather than duplicates;
- ``close_from_report`` propagates a decision to the card and archives sibling plans.
"""

from __future__ import annotations

import hashlib
import json
import re

from .paths import Paths
from .store import (
    file_lock,
    month_dir,
    now_ts,
    read_json,
    safe_id,
    shorten,
    ts_str,
    write_json,
)

PRIORITIES = ("P0", "P1", "P2", "P3")
PRIORITY_LABELS = {"P0": "立即", "P1": "今天", "P2": "本周", "P3": "知悉"}


class TaskBoard:
    def __init__(self, paths: Paths) -> None:
        self._paths = paths

    # -- persistence ---------------------------------------------------------
    def _load(self) -> dict:
        data = read_json(self._paths.board, None)
        if not isinstance(data, dict) or not isinstance(data.get("tasks"), dict):
            data = {"tasks": {}}
        return data

    def _save(self, board: dict) -> None:
        board["updated_at"] = ts_str()
        write_json(self._paths.board, board)

    def _lock(self):
        return file_lock(self._paths.lock("tasks"))

    # -- lookup --------------------------------------------------------------
    @staticmethod
    def find_by_id(board: dict, task_id: str) -> dict | None:
        target = str(task_id or "").strip().upper()
        for task in board["tasks"].values():
            if str(task.get("id") or "").upper() == target:
                return task
        return None

    @staticmethod
    def find_by_ref(board: dict, ref: str) -> dict | None:
        return board["tasks"].get(ref)

    def by_id(self, task_id: str) -> dict | None:
        return self.find_by_id(self._load(), task_id)

    def by_ref(self, ref: str) -> dict | None:
        return self._load()["tasks"].get(ref)

    @staticmethod
    def _unique_id(board: dict, wanted: str, ref: str) -> str:
        base = safe_id(wanted, "TASK").upper()
        taken = {str(t.get("id") or "").upper(): r for r, t in board["tasks"].items()}
        if taken.get(base) in (None, ref):
            return base
        n = 2
        while taken.get("%s-%d" % (base, n)) not in (None, ref):
            n += 1
        return "%s-%d" % (base, n)

    @staticmethod
    def _priority_max(a: str, b: str) -> str:
        ia = PRIORITIES.index(a) if a in PRIORITIES else 3
        ib = PRIORITIES.index(b) if b in PRIORITIES else 3
        return PRIORITIES[min(ia, ib)]

    # -- upsert --------------------------------------------------------------
    def _upsert_one(self, board: dict, event: dict) -> dict | None:
        priority = event.get("priority") or "P3"
        if priority not in ("P0", "P1", "P2"):
            return None
        ref = event.get("task_ref") or ("event:%s" % event.get("key"))
        if not ref:
            return None
        task = board["tasks"].get(ref)
        if task is None:
            wanted = event.get("display_id") or ("T-" + hashlib.sha1(ref.encode()).hexdigest()[:8].upper())
            task = {
                "id": self._unique_id(board, wanted, ref),
                "taskable": bool(event.get("taskable", True)),
                "ref": ref,
                "source": event.get("source") or "",
                "kind": event.get("kind") or "任务",
                "title": event.get("task_title") or event.get("title") or "未命名任务",
                "project": event.get("project") or "",
                "state": event.get("state") or "",
                "priority": priority,
                "due": event.get("due") or "",
                "link": event.get("url") or "",
                "what_raw": event.get("snippet") or "",
                "action_raw": event.get("action_hint") or "查看并处理",
                "what": "",
                "action": "",
                "deadline": "",
                "enriched": False,
                "status": "open",
                "plans": [],
                "created_ts": float(event.get("ts") or now_ts()),
                "updated_ts": now_ts(),
            }
            board["tasks"][ref] = task
            return task

        if task.get("status") != "open":
            task["updated_ts"] = now_ts()
            return task
        if event.get("taskable", True) is False:
            task["taskable"] = False
        if event.get("kind") == "任务":
            task["kind"] = "任务"
        task["title"] = event.get("task_title") or event.get("title") or task.get("title")
        task["project"] = event.get("project") or task.get("project")
        task["state"] = event.get("state") or task.get("state")
        task["priority"] = self._priority_max(task.get("priority") or "P3", priority)
        task["due"] = event.get("due") or task.get("due")
        task["link"] = event.get("url") or task.get("link")
        task["what_raw"] = event.get("snippet") or task.get("what_raw")
        if event.get("action_hint"):
            task["action_raw"] = event["action_hint"]
        task["updated_ts"] = now_ts()
        if not task.get("what"):
            task["what"] = task.get("what_raw") or ""
        if not task.get("action"):
            task["action"] = task.get("action_raw") or ""
        return task

    def _prune_untaskable(self, board: dict) -> int:
        removed = 0
        for ref, task in list(board["tasks"].items()):
            if task.get("taskable") is False and not task.get("plans") and task.get("status") == "open":
                del board["tasks"][ref]
                removed += 1
        return removed

    def upsert_events(self, events: list[dict]) -> int:
        if not events:
            return 0
        with self._lock():
            board = self._load()
            count = 0
            for event in events:
                if self._upsert_one(board, event):
                    count += 1
            removed = self._prune_untaskable(board)
            if count or removed:
                self._save(board)
        return count

    def upsert_event(self, event: dict) -> dict | None:
        with self._lock():
            board = self._load()
            task = self._upsert_one(board, event)
            if task:
                self._save(board)
            return task

    # -- enrichment & plans --------------------------------------------------
    def enrich(self, task_id: str, what: str = "", action: str = "",
               deadline: str = "", priority: str = "") -> bool:
        if not task_id:
            return False
        with self._lock():
            board = self._load()
            task = self.find_by_id(board, task_id)
            if not task:
                return False
            if what:
                task["what"] = what
            if action:
                task["action"] = action
            if deadline:
                task["deadline"] = deadline
            if priority in PRIORITIES:
                task["priority"] = priority
            task["enriched"] = True
            task["updated_ts"] = now_ts()
            self._save(board)
            return True

    def attach_plan(self, task_id: str, record: dict) -> dict | None:
        with self._lock():
            board = self._load()
            task = self.find_by_id(board, task_id)
            if not task:
                return None
            plan = {
                "report_id": record.get("report_id"),
                "ai": record.get("ai") or "",
                "host": record.get("host") or "",
                "title": record.get("title") or "",
                "summary": record.get("summary") or "",
                "body": shorten(record.get("body") or "", 1200),
                "options": record.get("options") or [],
                "received_at": record.get("received_at") or ts_str(),
                "received_ts": float(record.get("received_ts") or now_ts()),
                "snapshot": record.get("snapshot") or "",
            }
            plans = task.setdefault("plans", [])
            plans[:] = [p for p in plans if p.get("report_id") != plan["report_id"]]
            plans.append(plan)
            plans.sort(key=lambda p: p.get("received_ts") or 0)
            task["updated_ts"] = now_ts()
            self._save(board)
            return task

    # -- reads ---------------------------------------------------------------
    @staticmethod
    def _visible(task: dict) -> bool:
        if task.get("status") != "open":
            return False
        if task.get("priority") == "P3" and not task.get("plans"):
            return False
        return True

    def open_tasks(self) -> list[dict]:
        tasks = [t for t in self._load()["tasks"].values() if self._visible(t)]
        tasks.sort(key=lambda t: (PRIORITIES.index(t.get("priority") or "P3"),
                                  -float(t.get("updated_ts") or 0)))
        return tasks

    def counts(self) -> dict:
        board = self._load()
        result = {"open": 0, "plans": 0}
        for task in board["tasks"].values():
            if self._visible(task):
                result["open"] += 1
            result["plans"] += len(task.get("plans") or [])
        return result

    @staticmethod
    def display_title(task: dict) -> str:
        title = str(task.get("title") or "")
        task_id = str(task.get("id") or "")
        if task_id and title.upper().startswith(task_id.upper()):
            title = title[len(task_id):].lstrip(" :：-—")
        return title or task_id or "未命名任务"

    # -- rendering -----------------------------------------------------------
    @staticmethod
    def _one_line(text: object, limit: int) -> str:
        value = re.sub(r"\s+", " ", str(text or "")).strip()
        return value if len(value) <= limit else value[: limit - 1] + "…"

    def render_open_md(self, board: dict | None = None) -> str:
        board = board or self._load()
        tasks = [t for t in board["tasks"].values() if self._visible(t)]
        tasks.sort(key=lambda t: (PRIORITIES.index(t.get("priority") or "P3"),
                                  -float(t.get("updated_ts") or 0)))
        lines = [
            "# 待处理任务（供 AI 出方案）",
            "",
            "更新时间：%s" % (board.get("updated_at") or "—"),
            "",
            "## 给 AI 的说明",
            "",
            "1. 从下面挑任务，写一份方案 JSON（见 `docs/REPORT_FORMAT.md`）。",
            "2. JSON 必须带 `task_id`，值就是任务编号（例如 `PLANE-129`）。",
            "3. 投递到 `inbox/pending/`，或 `POST /submit`（带 `X-Auth-Token`）。",
            "4. 不同 AI 各交各的，一个任务可以有多份方案。",
            "5. 这里只显示已收到方案的份数，不展示别人的方案内容。",
            "",
        ]
        if not tasks:
            lines.append("暂无待处理任务。")
            lines.append("")
            return "\n".join(lines)
        for task in tasks:
            priority = task.get("priority") or "P3"
            source = {"plane": "Plane", "mail": "邮箱"}.get(task.get("source"), task.get("source"))
            meta = source
            if task.get("project"):
                meta += " / " + task["project"]
            if task.get("state"):
                meta += "（%s）" % task["state"]
            plans = task.get("plans") or []
            lines.append("## [%s %s] %s" % (priority, PRIORITY_LABELS.get(priority, ""),
                                            self.display_title(task)))
            lines.append("")
            lines.append("- 任务编号: `%s`" % task.get("id"))
            lines.append("- 来源: %s" % meta)
            lines.append("- 是什么: %s" % self._one_line(
                task.get("what") or task.get("what_raw") or task.get("title"), 500))
            lines.append("- 需要做什么: %s" % self._one_line(
                task.get("action") or task.get("action_raw") or "查看并处理", 300))
            if task.get("due"):
                lines.append("- 截止: %s" % task["due"])
            if task.get("link"):
                lines.append("- 链接: %s" % task["link"])
            if plans:
                names = "、".join(sorted({p.get("ai") or "未知" for p in plans}))
                lines.append("- 已收到方案: %d 份（%s）" % (len(plans), names))
            else:
                lines.append("- 已收到方案: 0 份")
            lines.append("")
        return "\n".join(lines)

    def flush(self) -> bool:
        """Rewrite ``tasks/open.md`` when the board content hash or rendered text changed."""
        with self._lock():
            board = self._load()
            digest = hashlib.sha256(
                json.dumps(board["tasks"], ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest()
            changed = board.get("content_hash") != digest
            if changed:
                board["content_hash"] = digest
                self._save(board)
            md = self.render_open_md(board)
        old = self._paths.open_md.read_text(encoding="utf-8") if self._paths.open_md.exists() else ""
        if old != md:
            self._paths.open_md.write_text(md, encoding="utf-8")
            changed = True
        return changed

    @staticmethod
    def render_task_message(task: dict) -> str:
        lines = [
            "【任务方案】%s %s" % (task.get("id"), shorten(TaskBoard.display_title(task), 50)),
            "",
            "工作内容：%s" % TaskBoard._one_line(
                task.get("what") or task.get("what_raw") or "", 400),
            "需要你做：%s" % TaskBoard._one_line(
                task.get("action") or task.get("action_raw") or "查看并处理", 200),
        ]
        if task.get("due"):
            lines.append("截止：%s" % task["due"])
        if task.get("link"):
            lines.append("链接：%s" % task["link"])
        plans = task.get("plans") or []
        lines += ["", "AI 方案（%d 份）：" % len(plans)]
        for index, plan in enumerate(plans[:10], 1):
            lines.append("%d. %s（RPT: %s，%s）" % (
                index, plan.get("ai") or "未知 AI", plan.get("report_id"),
                (plan.get("received_at") or "")[5:16]))
            options = plan.get("options") or []
            if options:
                for opt in options[:8]:
                    line = "   - %s. %s" % (opt.get("id"), opt.get("title"))
                    if opt.get("desc"):
                        line += "：" + shorten(opt["desc"], 120)
                    lines.append(line)
            else:
                summary = plan.get("summary") or plan.get("body") or plan.get("title") or ""
                lines.append("   - 整体方案：%s" % shorten(summary, 300))
        if len(plans) > 10:
            lines.append("…… 另有 %d 份方案，见任务板。" % (len(plans) - 10))
        lines += [
            "",
            "决定方式：回复「采用 RPT-... A」；都不行回复「RPT-... 都否」。",
            "如果还想等其它 AI 的方案，先不回复，我会继续收。",
        ]
        return "\n".join(lines)

    # -- decision propagation ------------------------------------------------
    def _plan_lines(self, plan: dict, chosen_option: str | None = None) -> list[str]:
        lines = []
        options = plan.get("options") or []
        if options:
            for opt in options:
                line = "- %s. %s" % (opt.get("id"), opt.get("title"))
                if opt.get("desc"):
                    line += "：%s" % shorten(opt["desc"], 200)
                if chosen_option and str(opt.get("id") or "").upper() == chosen_option:
                    line += "  ← 采用"
                lines.append(line)
        else:
            lines.append("- 整体方案：%s" % shorten(
                plan.get("summary") or plan.get("body") or plan.get("title") or "", 400))
        return lines

    def _write_task_decision(self, task: dict, result: str, chosen_report: str | None,
                             choice_label: str, note: str, by: str) -> str:
        if result == "adopted":
            path = month_dir(self._paths.adopted) / (safe_id(task.get("id"), "TASK") + ".md")
            header = "# 任务决策：采用 %s %s" % (task.get("id"), self.display_title(task))
        else:
            path = month_dir(self._paths.rejected) / (safe_id(task.get("id"), "TASK") + ".md")
            header = "# 任务废案：%s %s" % (task.get("id"), self.display_title(task))
        chosen = next((p for p in task.get("plans") or [] if p.get("report_id") == chosen_report), None)
        lines = [
            header,
            "",
            "- 决策时间: %s" % ts_str(),
            "- 决策人: %s" % by,
            "- 任务编号: `%s`" % task.get("id"),
            "- 任务来源: %s%s" % (task.get("source"),
                                (" / " + task["project"]) if task.get("project") else ""),
            "- 是什么: %s" % self._one_line(task.get("what") or task.get("what_raw") or "", 500),
            "- 需要做什么: %s" % self._one_line(task.get("action") or task.get("action_raw") or "", 300),
        ]
        if task.get("link"):
            lines.append("- 链接: %s" % task["link"])
        if result == "adopted" and chosen:
            lines.append("- 采用方案: %s（RPT: %s）%s" % (
                chosen.get("ai") or "未知 AI", chosen.get("report_id"),
                ("· " + choice_label) if choice_label else ""))
            if chosen.get("summary"):
                lines.append("- 方案摘要: %s" % shorten(chosen["summary"], 400))
        else:
            lines.append("- 结论: 全部方案不采用（废案）")
        if note:
            lines += ["", "## 决策理由 / 备注", "", note]
        lines += ["", "## 全部方案", ""]
        for index, plan in enumerate(task.get("plans") or [], 1):
            if result == "adopted" and plan.get("report_id") == chosen_report:
                mark = "【采用】"
            elif result == "adopted":
                mark = "【备用】"
            else:
                mark = "【废案】"
            lines.append("### %d. %s %s（RPT: %s）" % (
                index, mark, plan.get("ai") or "未知 AI", plan.get("report_id")))
            lines.append("")
            if plan.get("summary"):
                lines.append("摘要：%s" % shorten(plan["summary"], 400))
                lines.append("")
            chosen_option = None
            if result == "adopted" and plan.get("report_id") == chosen_report and choice_label:
                chosen_option = choice_label.split(".")[0].strip().upper()
            lines.extend(self._plan_lines(plan, chosen_option))
            if plan.get("snapshot"):
                lines.append("")
                lines.append("原始汇报: `%s`" % plan["snapshot"])
            lines.append("")
        path.write_text("\n".join(lines), encoding="utf-8")
        return str(path)

    def _write_backup_plan(self, task: dict, plan: dict, chosen_report: str, note: str) -> str:
        name = "%s-%s.md" % (safe_id(task.get("id"), "TASK"), safe_id(plan.get("report_id"), "RPT"))
        path = month_dir(self._paths.backup) / name
        lines = [
            "# 备用方案：%s · %s（RPT: %s）" % (
                task.get("id"), plan.get("ai") or "未知 AI", plan.get("report_id")),
            "",
            "- 归档时间: %s" % ts_str(),
            "- 任务: %s %s" % (task.get("id"), self.display_title(task)),
            "- 是什么: %s" % self._one_line(task.get("what") or task.get("what_raw") or "", 500),
            "- 需要做什么: %s" % self._one_line(task.get("action") or task.get("action_raw") or "", 300),
            "- 说明: 任务已采用 %s，本方案未采用，留作备用。" % chosen_report,
        ]
        if note:
            lines.append("- 备注: %s" % note)
        lines += ["", "## 方案", ""]
        lines.extend(self._plan_lines(plan))
        if plan.get("snapshot"):
            lines += ["", "原始汇报: `%s`" % plan["snapshot"]]
        lines.append("")
        path.write_text("\n".join(lines), encoding="utf-8")
        return str(path)

    def close_from_report(self, report_id: str, result: str, note: str = "",
                          by: str = "用户", record: dict | None = None) -> dict | None:
        """Close the card a decided report was attached to.

        ``record`` is the decided report dict from the Reports store; when omitted
        it is looked up from ``reports.json`` for backwards compatibility.
        """
        if record is None:
            states = read_json(self._paths.reports, {}) or {}
            record = states.get(report_id)
        if not record:
            return None
        task_id = record.get("task_id")
        if not task_id:
            return None
        with self._lock():
            board = self._load()
            task = self.find_by_id(board, task_id)
            if not task:
                return None
            if task.get("status") != "open":
                return task
            chosen_report = report_id if result == "adopted" else None
            task["status"] = "adopted" if result == "adopted" else "rejected"
            task["decision"] = {
                "result": result,
                "chosen_report": chosen_report,
                "note": note,
                "by": by,
                "at": ts_str(),
                "at_ts": now_ts(),
            }
            task["updated_ts"] = now_ts()
            chosen_plan = next(
                (p for p in task.get("plans") or [] if p.get("report_id") == chosen_report), None)
            if result == "adopted" and chosen_plan:
                task["decision"]["chosen_ai"] = chosen_plan.get("ai")
                task["decision"]["chosen_options"] = chosen_plan.get("options") or []
            choice_label = ""
            if result == "adopted":
                choice_label = (record.get("decision") or {}).get("label") or ""
            decision_path = self._write_task_decision(
                task, result, chosen_report, choice_label, note, by)
            backup_paths = []
            for plan in task.get("plans") or []:
                if plan.get("report_id") == chosen_report:
                    continue
                if result == "adopted":
                    backup_paths.append(self._write_backup_plan(task, plan, chosen_report or "", note))
            task["decision"]["record"] = decision_path
            task["decision"]["backup_records"] = backup_paths
            board["tasks"][task["ref"]] = task
            self._save(board)
        self.flush()
        return task
