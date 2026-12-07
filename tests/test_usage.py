import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_hub import topology
from agent_hub.config import Settings, load_settings
from agent_hub.events import Event, Task, Verdict
from agent_hub.management import Hub
from agent_hub.stages.decide import Decider
from agent_hub.stages.worker import make_worker
from agent_hub.usage import PriceBook, UsageLedger, render_summary


def make_settings(**overrides) -> Settings:
    base = load_settings()
    return Settings(**{**base.__dict__, **overrides})


class UsageLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ledger = UsageLedger(self.tmp / "usage.jsonl")

    def record(self, task_id: str, role: str, prompt: int, completion: int) -> None:
        self.ledger.record(
            task_id=task_id, role=role, model=role + "-model",
            usage={"prompt_tokens": prompt, "completion_tokens": completion,
                   "total_tokens": prompt + completion},
            title="Fix typo",
        )

    def test_records_are_aggregated_by_agent_and_task(self):
        self.record("t1", "judge", 100, 20)
        self.record("t1", "fast", 80, 10)
        summary = self.ledger.summary()
        self.assertEqual(summary["calls"], 2)
        self.assertEqual(summary["tasks"], 1)
        self.assertEqual(summary["agents"]["judge"]["total_tokens"], 120)
        self.assertEqual(summary["agents"]["judge"]["models"], ["judge-model"])
        self.assertEqual(summary["agents"]["fast"]["total_tokens"], 90)
        self.assertEqual(summary["totals"]["total_tokens"], 210)
        self.assertEqual(summary["task_list"][0]["task_id"], "t1")
        self.assertEqual(summary["task_list"][0]["agents"]["fast"]["total_tokens"], 90)

    def test_prices_and_routing_savings(self):
        self.record("t1", "judge", 100, 20)
        self.record("t1", "fast", 80, 10)
        prices = PriceBook(
            input={"judge": 1.0, "fast": 0.1, "smart": 0.5},
            output={"judge": 2.0, "fast": 0.2, "smart": 1.0},
        )
        summary = self.ledger.summary(prices)
        self.assertAlmostEqual(summary["agents"]["judge"]["cost"], 0.000140)
        self.assertAlmostEqual(summary["agents"]["fast"]["cost"], 0.000010)
        self.assertAlmostEqual(summary["totals"]["cost"], 0.000150)
        self.assertAlmostEqual(summary["baseline_cost"], 0.000190)
        self.assertAlmostEqual(summary["savings"], 0.000040)
        self.assertAlmostEqual(summary["savings_ratio"], 0.000040 / 0.000190)
        task = summary["task_list"][0]
        self.assertAlmostEqual(task["savings"], 0.000040)

    def test_zero_prices_only_report_tokens(self):
        self.record("t1", "judge", 10, 2)
        summary = self.ledger.summary()
        self.assertFalse(summary["priced"])
        self.assertIsNone(summary["baseline_cost"])
        self.assertIsNone(summary["savings"])
        text = render_summary(summary)
        self.assertIn("judge", text)
        self.assertIn("仅统计 token", text)

    def test_render_includes_task_and_savings(self):
        self.record("t1", "judge", 100, 20)
        self.record("t1", "fast", 80, 10)
        prices = PriceBook(
            input={"judge": 1.0, "fast": 0.1, "smart": 0.5},
            output={"judge": 2.0, "fast": 0.2, "smart": 1.0},
        )
        text = render_summary(self.ledger.summary(prices))
        self.assertIn("Fix typo", text)
        self.assertIn("估算节省", text)
        self.assertIn("省 0.000040", text)

    def test_corrupt_and_expired_records_are_skipped(self):
        old = {"ts": "2020-01-01T00:00:00+00:00", "task_id": "old", "role": "judge",
               "prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
        with open(self.ledger.path, "a", encoding="utf-8") as handle:
            handle.write("{not json}\n")
            handle.write(json.dumps(old) + "\n")
        self.record("new", "fast", 10, 2)
        summary = self.ledger.summary(days=7)
        self.assertEqual(summary["calls"], 1)
        self.assertEqual(summary["task_list"][0]["task_id"], "new")
        self.assertGreaterEqual(summary["skipped"], 1)

    def test_negative_price_is_rejected(self):
        with patch.dict(os.environ, {"PRICE_FAST_INPUT": "-1"}):
            with self.assertRaises(ValueError):
                load_settings()


class DeciderUsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.settings = make_settings(state_dir=self.tmp, jev_model="judge-model")

    def test_judge_usage_is_recorded_against_task(self):
        judge = Mock()
        judge.judge.return_value = Verdict(
            complexity="simple", model=topology.MODEL_COMMAND,
            topic="task.worker.command.issue", confidence=0.9, reason="docs",
            usage={"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
        )
        publisher = Mock()
        Decider(publisher, judge, self.settings)(
            {"event": Event(source="gitlab", kind="issue", title="Fix typo", body="fix").to_dict()},
            None, None,
        )
        task_id = publisher.publish.call_args.args[2]["task"]["task_id"]
        records = UsageLedger(self.tmp / "usage.jsonl").records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["task_id"], task_id)
        self.assertEqual(records[0]["role"], "judge")
        self.assertEqual(records[0]["model"], "judge-model")
        self.assertEqual(records[0]["total_tokens"], 15)


class WorkerUsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.settings = make_settings(
            state_dir=self.tmp, worker_backend="openai",
            smart_model_name="big", fast_model_name="small",
        )
        self.task = Task(
            task_id="task-1",
            event={"event_id": "ev-1", "title": "Fix typo"},
            verdict={"model": topology.MODEL_COMMAND},
            queue=topology.Q_WORKER_FAST,
            model=topology.MODEL_COMMAND,
        )

    def run_worker(self, result):
        publisher = Mock()
        worker = make_worker(
            self.settings, publisher, model=topology.MODEL_COMMAND,
            handler=lambda task: result,
        )
        worker({"task": self.task.to_dict()}, None, None)
        return publisher

    def test_worker_usage_is_recorded_against_task(self):
        publisher = self.run_worker({
            "summary": "ok", "action": "none", "needs_human": False,
            "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
        })
        records = UsageLedger(self.tmp / "usage.jsonl").records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["task_id"], "task-1")
        self.assertEqual(records[0]["role"], "fast")
        self.assertEqual(records[0]["model"], "small")
        self.assertEqual(records[0]["total_tokens"], 25)
        self.assertTrue(publisher.publish.called)

    def test_echo_result_writes_no_record(self):
        self.run_worker({"summary": "ok", "action": "none", "needs_human": False})
        self.assertEqual(UsageLedger(self.tmp / "usage.jsonl").records(), [])


class StatusUsageTests(unittest.TestCase):
    def test_status_includes_token_summary(self):
        tmp = Path(tempfile.mkdtemp())
        settings = make_settings(
            state_dir=tmp, management_dir=tmp / "management",
            push_channels=(), push_email_enabled=False,
        )
        UsageLedger(tmp / "usage.jsonl").record(
            task_id="t1", role="judge", model="judge-model",
            usage={"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
        )
        text = Hub(settings).status()
        self.assertIn("Token: 合计 12", text)
        self.assertIn("judge 12", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
