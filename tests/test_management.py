"""Unit tests for agent_hub.management (stdlib unittest, no broker required).

Run:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from agent_hub.config import Settings, load_settings
from agent_hub.management import Hub
from agent_hub.management.board import TaskBoard
from agent_hub.management.reports import DecisionError
from agent_hub.management.store import LockBusy, file_lock, human_age, shorten


def make_settings(**overrides) -> Settings:
    base = load_settings()
    return Settings(**{**base.__dict__, **overrides})


class ManagementBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        self.root = Path(self._tmp) / "management"
        self.settings = make_settings(management_dir=self.root,
                                      push_channels=(), push_email_enabled=False)
        self.hub = Hub(self.settings)

    def register(self, **overrides):
        record = {
            "report_id": "RPT-1",
            "ai": "claude@ws1",
            "title": "某任务的方案",
            "summary": "补一条校验",
            "kind": "solution",
            "task_id": None,
            "received_at": "2026-12-01 10:00:00",
            "received_ts": time.time(),
            "options": [
                {"id": "A", "title": "增量校验", "desc": "保存前校验", "risk": "低"},
                {"id": "B", "title": "全量巡检", "desc": "定时任务", "risk": "中"},
            ],
            "snapshot": "",
            "status": "awaiting_decision",
        }
        record.update(overrides)
        self.hub.reports.register(record)
        return record


class StoreTests(unittest.TestCase):
    def test_human_age_buckets(self):
        self.assertEqual(human_age(5), "5 秒")
        self.assertEqual(human_age(125), "2 分钟")
        self.assertEqual(human_age(7200), "2 小时")
        self.assertEqual(human_age(172800), "2 天")

    def test_shorten_appends_ellipsis(self):
        self.assertEqual(shorten("abcdef", 3), "ab…")
        self.assertEqual(shorten("ab", 10), "ab")
        self.assertEqual(shorten(None, 5), "")

    def test_non_blocking_lock_raises_when_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.lock"
            with file_lock(path, blocking=False):
                with self.assertRaises(LockBusy):
                    with file_lock(path, blocking=False):
                        pass


class BoardTests(ManagementBase):
    def test_upsert_creates_card_with_stable_id(self):
        card = self.hub.board.upsert_event({
            "task_ref": "PLANE-129", "title": "T", "priority": "P1",
        })
        self.assertEqual(card["priority"], "P1")
        again = self.hub.board.upsert_event({
            "task_ref": "PLANE-129", "title": "T", "priority": "P1",
        })
        self.assertEqual(card["id"], again["id"])

    def test_p3_without_plans_is_hidden_until_planned(self):
        card = self.hub.board.upsert_event({
            "task_ref": "K1", "title": "low prio", "priority": "P1",
        })
        self.hub.board.enrich(card["id"], priority="P3")
        self.assertEqual(self.hub.board.counts()["open"], 0)
        self.hub.board.attach_plan(card["id"], {"report_id": "RPT-1", "ai": "x"})
        self.assertEqual(self.hub.board.counts()["open"], 1)

    def test_attach_plan_replaces_same_report(self):
        card = self.hub.board.upsert_event({"task_ref": "K", "title": "t", "priority": "P1"})
        self.hub.board.attach_plan(card["id"], {"report_id": "RPT-1", "ai": "a", "title": "v1"})
        self.hub.board.attach_plan(card["id"], {"report_id": "RPT-1", "ai": "a", "title": "v2"})
        plans = self.hub.board.by_id(card["id"])["plans"]
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["title"], "v2")

    def test_priority_only_escalates(self):
        card = self.hub.board.upsert_event({"task_ref": "K", "title": "t", "priority": "P1"})
        self.hub.board.upsert_event({"task_ref": "K", "title": "t", "priority": "P3"})
        self.assertEqual(self.hub.board.by_id(card["id"])["priority"], "P1")

    def test_flush_writes_open_md(self):
        self.hub.board.upsert_event({"task_ref": "K", "title": "可见任务", "priority": "P1"})
        self.assertTrue(self.hub.board.flush())
        text = self.hub.paths.open_md.read_text(encoding="utf-8")
        self.assertIn("可见任务", text)
        self.assertFalse(self.hub.board.flush())

    def test_display_title_strips_id_prefix(self):
        task = {"id": "PLANE-129", "title": "PLANE-129 修复巡检"}
        self.assertEqual(TaskBoard.display_title(task), "修复巡检")


class DecisionTests(ManagementBase):
    def test_adopt_closes_task_and_backs_up_siblings(self):
        card = self.hub.board.upsert_event({"task_ref": "K", "title": "t", "priority": "P1"})
        self.register(task_id=card["id"])
        self.hub.board.attach_plan(card["id"], self.register(task_id=card["id"]))

        outcome = self.hub.adopt("RPT-1", "A", note="低风险")
        self.assertIn("采用", outcome["text"])
        self.assertTrue(Path(outcome["record"]).is_file())
        self.assertEqual(len(outcome["backup_records"]), 1)
        self.assertEqual(self.hub.board.by_id(card["id"])["status"], "adopted")

    def test_reject_marks_task_rejected(self):
        card = self.hub.board.upsert_event({"task_ref": "K", "title": "t", "priority": "P1"})
        self.register(task_id=card["id"])
        self.hub.board.attach_plan(card["id"], self.register(task_id=card["id"]))

        outcome = self.hub.reject("RPT-1", note="不用了")
        self.assertIn("废案", outcome["text"])
        self.assertEqual(self.hub.board.by_id(card["id"])["status"], "rejected")

    def test_cannot_decide_twice(self):
        self.register()
        self.hub.adopt("RPT-1", "A")
        with self.assertRaises(DecisionError):
            self.hub.adopt("RPT-1", "B")

    def test_invalid_choice_is_rejected(self):
        self.register()
        with self.assertRaises(DecisionError):
            self.hub.adopt("RPT-1", "Z")

    def test_missing_report_is_rejected(self):
        with self.assertRaises(DecisionError):
            self.hub.adopt("RPT-nope", "A")

    def test_single_option_defaults_when_choice_omitted(self):
        self.register(options=[{"id": "A", "title": "only"}])
        self.assertIn("A. only", self.hub.adopt("RPT-1", None)["text"])

    def test_awaiting_listing_excludes_decided(self):
        self.register()
        self.assertIn("RPT-1", self.hub.reports.render_list())
        self.hub.adopt("RPT-1", "A")
        self.assertNotIn("RPT-1", self.hub.reports.render_list())


class OutboxTests(ManagementBase):
    def test_failed_send_stays_pending(self):
        self.hub.outbox.enqueue("标题", "正文")
        result = self.hub.outbox.flush(limit=1)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(self.hub.outbox.stats()["pending"], 1)
        self.assertEqual(self.hub.outbox.stats()["sent"], 0)

    def test_retry_all_requeues_failed(self):
        # max_attempts=0 means "never give up", so the first failure stays pending.
        msg_id = self.hub.outbox.enqueue("标题", "正文", max_attempts=0)
        self.hub.outbox.flush(limit=1)
        self.assertEqual(self.hub.outbox.stats()["pending"], 1)
        # Simulate an operator having dead-lettered it, then retry-all.
        (self.hub.paths.outbox_pending / (msg_id + ".json")).rename(
            self.hub.paths.outbox_failed / (msg_id + ".json"))
        count = self.hub.outbox.retry_all()
        self.assertEqual(count, 1)
        self.assertGreaterEqual(self.hub.outbox.stats()["pending"], 1)

    def test_giveup_hook_fires_past_max_attempts(self):
        seen = []
        self.hub.outbox.enqueue("标题", "正文", max_attempts=1)
        self.hub.outbox.flush(limit=1, on_giveup=seen.append)
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.hub.outbox.stats()["failed"], 1)


class IncidentTests(ManagementBase):
    def test_raise_then_resolve(self):
        inc_id, alerted = self.hub.incidents.raise_incident(
            "k", "标题", "现象", "影响", "修复方案")
        self.assertTrue(alerted)
        self.assertEqual(len(self.hub.incidents.list_open()), 1)
        self.hub.incidents.resolve(inc_id, note="好了")
        self.assertEqual(len(self.hub.incidents.list_open()), 0)

    def test_same_key_dedupes_and_counts(self):
        first, _ = self.hub.incidents.raise_incident("k", "t", "s", "i", "f")
        second, alerted = self.hub.incidents.raise_incident("k", "t", "s", "i", "f")
        self.assertEqual(first, second)
        self.assertFalse(alerted)  # alert cooldown suppresses the repeat
        item = self.hub.incidents._load()["items"]["k"]
        self.assertEqual(item["count"], 2)

    def test_resolve_key_clears_open_incident(self):
        self.hub.incidents.raise_incident("k", "t", "s", "i", "f")
        inc_id = self.hub.incidents.resolve_key("k", "恢复")
        self.assertIsNotNone(inc_id)
        self.assertEqual(len(self.hub.incidents.list_open()), 0)
        # A second resolve on an already-resolved key is a no-op.
        self.assertIsNone(self.hub.incidents.resolve_key("k", "again"))

    def test_ack_moves_to_confirmed(self):
        inc_id, _ = self.hub.incidents.raise_incident("k", "t", "s", "i", "f")
        self.hub.incidents.ack(inc_id)
        item = self.hub.incidents._load()["items"]["k"]
        self.assertEqual(item["status"], "confirmed")


class PatrolTests(ManagementBase):
    def test_run_records_heartbeat_and_log(self):
        stats = self.hub.patrol.run()
        self.assertIn("elapsed", stats)
        state = json.loads((self.root / "patrol.json").read_text(encoding="utf-8"))
        self.assertTrue(state["last_ok"])
        self.assertEqual(state["runs"], 1)

    def test_corrupt_state_raises_incident(self):
        (self.root / "reports.json").write_text("{broken", encoding="utf-8")
        self.hub.patrol.run()
        keys = {i["key"] for i in self.hub.incidents.list_open()}
        self.assertIn("state-corrupt", keys)

    def test_stale_consumer_raises_incident(self):
        (self.root / "consumer-heartbeat.json").write_text(
            json.dumps({"ts": time.time() - 3600, "at": "long ago"}), encoding="utf-8")
        self.hub.patrol.run()
        keys = {i["key"] for i in self.hub.incidents.list_open()}
        self.assertIn("consumer-stale", keys)

    def test_heartbeat_method_refreshes_stamp(self):
        self.hub.heartbeat()
        data = json.loads((self.root / "consumer-heartbeat.json").read_text(encoding="utf-8"))
        self.assertIn("ts", data)


class StatusTests(ManagementBase):
    def test_status_reports_all_sections(self):
        self.register()
        text = self.hub.status()
        for token in ("管理大盘", "汇报总数", "任务板", "推送队列", "未解决异常"):
            self.assertIn(token, text)


class HandoffTests(ManagementBase):
    def _task(self, event_id="ev-1"):
        return {
            "task_id": "t-1",
            "event": {"source": "gitlab", "kind": "merge_request", "event_id": event_id,
                      "title": "harden auth", "body": "security refactor", "url": "http://g/1"},
            "verdict": {"priority": "high", "model": "claude"},
        }

    def test_needs_human_creates_board_card(self):
        card = self.hub.record_task_result(
            self._task(), {"needs_human": True, "title": "评审 MR", "action": "合并", "priority": "P1"})
        self.assertIsNotNone(card)
        self.assertEqual(card["priority"], "P1")
        self.assertEqual(self.hub.board.counts()["open"], 1)

    def test_plain_result_creates_nothing(self):
        self.assertIsNone(self.hub.record_task_result(self._task(), {"summary": "ok"}))
        self.assertEqual(self.hub.board.counts()["open"], 0)

    def test_priority_derived_from_verdict_when_missing(self):
        task = self._task()
        task["verdict"]["priority"] = "urgent"
        card = self.hub.record_task_result(task, {"needs_human": True, "title": "x"})
        self.assertEqual(card["priority"], "P0")

    def test_heartbeat_written(self):
        self.hub.heartbeat()
        self.assertTrue((self.root / "consumer-heartbeat.json").is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
