"""Unit tests for agent_hub (stdlib unittest, no extra dependencies).

Run:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import email
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub import topology
from agent_hub.config import Settings, load_settings
from agent_hub.dedupe import DedupeStore
from agent_hub.events import Event, Task, Verdict, digest, squeeze, token_usage
from agent_hub.judge import HeuristicJudge, OpenAIJudge, apply_policy, build_judge, _parse_json
from agent_hub.sources import gitlab
from agent_hub.sources.email_source import event_from_message


def make_settings(**overrides) -> Settings:
    base = load_settings()
    return Settings(**{**base.__dict__, **overrides})


class EventTests(unittest.TestCase):
    def test_squeeze_collapses_whitespace_and_truncates(self):
        self.assertEqual(squeeze("a \n\t b   c"), "a b c")
        self.assertEqual(len(squeeze("x" * 100, 10)), 10)

    def test_dedupe_key_is_deterministic_and_content_sensitive(self):
        a = Event(source="gitlab", kind="issue", title="t", body="b")
        b = Event(source="gitlab", kind="issue", title="t", body="b")
        c = Event(source="gitlab", kind="issue", title="t", body="b2")
        self.assertEqual(a.dedupe_key, b.dedupe_key)
        self.assertNotEqual(a.dedupe_key, c.dedupe_key)
        self.assertEqual(a.dedupe_key, digest("gitlab", "issue", "t", "b"))

    def test_source_is_normalized(self):
        ev = Event(source="  GITLAB ", kind="issue", title="t", body="b")
        self.assertEqual(ev.source, "gitlab")

    def test_from_dict_ignores_unknown_fields(self):
        ev = Event.from_dict({"source": "email", "kind": "email", "title": "t",
                              "body": "b", "bogus": 1})
        self.assertEqual(ev.source, "email")
        self.assertFalse(hasattr(ev, "bogus"))

    def test_round_trip_through_dict(self):
        ev = Event(source="email", kind="email", title="hi", body="there", labels=["x"])
        self.assertEqual(Event.from_dict(ev.to_dict()).to_dict(), ev.to_dict())

    def test_task_round_trip(self):
        task = Task(task_id="t1", event={"title": "x"}, verdict={"model": "claude"},
                    queue=topology.Q_WORKER_SMART, model="claude")
        self.assertEqual(Task.from_dict(task.to_dict()).task_id, "t1")

    def test_token_usage_keeps_only_nonnegative_integers(self):
        self.assertEqual(
            token_usage({"usage": {"prompt_tokens": 12, "completion_tokens": 3,
                                   "total_tokens": 15, "extra": 1}}),
            {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
        )
        self.assertEqual(token_usage({"usage": {"prompt_tokens": -1, "completion_tokens": True,
                                                "total_tokens": 2.5}}), {})
        self.assertEqual(token_usage({}), {})
        self.assertEqual(token_usage({"usage": []}), {})

    def test_verdict_usage_round_trip_and_omission(self):
        verdict = Verdict(complexity="simple", model="command", topic="t", confidence=0.9,
                          reason="r", usage={"total_tokens": 15})
        self.assertEqual(verdict.to_dict()["usage"], {"total_tokens": 15})
        self.assertEqual(Verdict.from_dict(verdict.to_dict()).usage, {"total_tokens": 15})
        plain = Verdict(complexity="simple", model="command", topic="t", confidence=0.9, reason="r")
        self.assertNotIn("usage", plain.to_dict())


class JudgeTests(unittest.TestCase):
    def setUp(self):
        self.settings = make_settings(gitlab_complex_labels=("urgent", "critical", "security"))
        self.judge = HeuristicJudge(self.settings)

    def verdict(self, title, body="", labels=None, source="gitlab", kind="merge_request"):
        ev = Event(source=source, kind=kind, title=title, body=body, labels=labels or [])
        return self.judge.judge(ev)

    def test_trivial_docs_change_is_simple_on_command(self):
        v = self.verdict("fix typo in README", "Corrected a spelling mistake in the docs.")
        self.assertEqual(v.complexity, "simple")
        self.assertEqual(v.model, topology.MODEL_COMMAND)
        self.assertEqual(v.topic, topology.task_key(topology.MODEL_COMMAND, "merge_request"))

    def test_security_label_escalates_to_complex_claude(self):
        v = self.verdict("harden auth", "refactor", labels=["security"])
        self.assertEqual(v.complexity, "complex")
        self.assertEqual(v.model, topology.MODEL_CLAUDE)

    def test_urgent_priority_detected(self):
        v = self.verdict("prod outage", "everything is down, P0")
        self.assertEqual(v.priority, "urgent")

    def test_pipeline_kind_is_penalized(self):
        simple = self.verdict("pipeline fixed", "", kind="pipeline")
        mr = self.verdict("pipeline fixed", "", kind="merge_request")
        self.assertLessEqual(simple.confidence, mr.confidence)

    def test_latency_is_recorded(self):
        self.assertGreaterEqual(self.verdict("x").latency_ms, 0)

    def test_apply_policy_escalates_low_confidence(self):
        v = Verdict(complexity="simple", model=topology.MODEL_COMMAND,
                    topic="task.worker.command.x", confidence=0.5, reason="r")
        out = apply_policy(v, self.settings, "issue")
        self.assertEqual(out.model, topology.MODEL_CLAUDE)
        self.assertEqual(out.topic, topology.task_key(topology.MODEL_CLAUDE, "issue"))
        self.assertIn("escalated", out.reason)

    def test_apply_policy_escalates_urgent(self):
        v = Verdict(complexity="simple", model=topology.MODEL_COMMAND,
                    topic="t", confidence=0.99, reason="r", priority="urgent")
        self.assertEqual(apply_policy(v, self.settings, "issue").model, topology.MODEL_CLAUDE)

    def test_apply_policy_keeps_confident_simple(self):
        v = Verdict(complexity="simple", model=topology.MODEL_COMMAND,
                    topic="t", confidence=0.95, reason="r")
        self.assertEqual(apply_policy(v, self.settings, "issue").model, topology.MODEL_COMMAND)

    def test_apply_policy_never_downgrades_complex(self):
        v = Verdict(complexity="complex", model=topology.MODEL_CLAUDE,
                    topic="t", confidence=0.1, reason="r")
        self.assertEqual(apply_policy(v, self.settings, "issue").model, topology.MODEL_CLAUDE)

    def test_build_judge_accepts_mock_alias(self):
        for alias in ("heuristic", "mock", "rule"):
            self.assertEqual(build_judge(make_settings(jev_backend=alias)).name, "heuristic")

    def test_build_judge_rejects_unknown_backend(self):
        with self.assertRaises(ValueError):
            build_judge(make_settings(jev_backend="nope"))

    def test_build_judge_requires_base_url_for_remote(self):
        with self.assertRaises(ValueError):
            build_judge(make_settings(jev_backend="openai", jev_base_url=""))

    def test_parse_json_handles_fences_and_prefixes(self):
        self.assertEqual(_parse_json('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(_parse_json('sure: {"b": 2} done'), {"b": 2})

    def test_parse_json_rejects_non_object(self):
        with self.assertRaises((ValueError, json.JSONDecodeError)):
            _parse_json("[1, 2]")


class OpenAIJudgeUsageTests(unittest.TestCase):
    def setUp(self):
        self.settings = make_settings(
            jev_backend="openai", jev_base_url="https://model.invalid/v1",
            jev_api_key="k", jev_model="m", jev_timeout=9,
        )
        self.event = Event(source="gitlab", kind="issue", title="typo in README", body="fix")

    def response(self, content: dict, usage: dict | None = None) -> dict:
        payload = {"choices": [{"message": {"content": json.dumps(content)}}]}
        if usage is not None:
            payload["usage"] = usage
        return payload

    @patch("agent_hub.judge.requests.post")
    def test_records_provider_usage(self, post):
        post.return_value.json.return_value = self.response(
            {"complexity": "simple", "confidence": 0.95, "reason": "docs", "tags": ["docs"]},
            {"prompt_tokens": 40, "completion_tokens": 8, "total_tokens": 48},
        )
        verdict = OpenAIJudge(self.settings).judge(self.event)
        self.assertEqual(verdict.judge, "openai")
        self.assertEqual(verdict.usage, {"prompt_tokens": 40, "completion_tokens": 8, "total_tokens": 48})

    @patch("agent_hub.judge.requests.post")
    def test_invalid_complexity_fallback_keeps_usage(self, post):
        post.return_value.json.return_value = self.response(
            {"complexity": "medium", "confidence": 0.9, "reason": "?"},
            {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        )
        verdict = OpenAIJudge(self.settings).judge(self.event)
        self.assertEqual(verdict.judge, "heuristic")
        self.assertEqual(verdict.usage, {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7})

    @patch("agent_hub.judge.requests.post")
    def test_missing_usage_is_omitted(self, post):
        post.return_value.json.return_value = self.response(
            {"complexity": "simple", "confidence": 0.9, "reason": "docs"},
        )
        verdict = OpenAIJudge(self.settings).judge(self.event)
        self.assertEqual(verdict.usage, {})
        self.assertNotIn("usage", verdict.to_dict())


class GitlabTests(unittest.TestCase):
    def test_merge_request_payload(self):
        payload = {"project": {"path_with_namespace": "acme/app", "web_url": "http://g/acme/app"},
                   "user": {"username": "luyh"},
                   "object_attributes": {"title": "Add API", "description": "desc",
                                         "url": "http://g/mr/1"},
                   "labels": [{"title": "backend"}, "urgent"]}
        ev = gitlab.event_from_payload("merge_request", payload, {})
        self.assertEqual(ev.title, "Add API")
        self.assertEqual(ev.actor, "luyh")
        self.assertEqual(ev.project, "acme/app")
        self.assertEqual(ev.labels, ["backend", "urgent"])
        self.assertEqual(ev.url, "http://g/mr/1")

    def test_push_payload_lists_commits(self):
        payload = {"ref": "refs/heads/main",
                   "commits": [{"id": "abcdef1234", "title": "first"}, {"id": "fff9999", "title": "second"}],
                   "project": {"web_url": "http://g/p"}, "user_username": "bob"}
        ev = gitlab.event_from_payload("push", payload, {})
        self.assertIn("push to refs/heads/main", ev.title)
        self.assertIn("first", ev.body)
        self.assertEqual(ev.actor, "bob")

    def test_pipeline_payload(self):
        payload = {"object_attributes": {"status": "failed", "id": 42, "ref": "main"},
                   "commits": [{"title": "c1"}], "project": {"web_url": "http://g/p"}}
        ev = gitlab.event_from_payload("pipeline", payload, {})
        self.assertIn("failed", ev.title)
        self.assertIn("42", ev.title)

    def test_unknown_kind_does_not_crash(self):
        ev = gitlab.event_from_payload("weird", {"object_kind": "weird"}, {})
        self.assertEqual(ev.kind, "weird")

    def test_event_uuid_header_used_as_id(self):
        ev = gitlab.event_from_payload("issue", {"object_attributes": {"title": "t"}},
                                       {"X-Gitlab-Event-UUID": "uuid-1"})
        self.assertEqual(ev.event_id, "uuid-1")


class WebhookAuthTests(unittest.TestCase):
    def test_no_secret_allows_anything(self):
        self.assertTrue(gitlab._verify(make_settings(gitlab_secret=""), b"", ""))

    def test_secret_requires_matching_token(self):
        s = make_settings(gitlab_secret="s3cret")
        self.assertTrue(gitlab._verify(s, b"", "s3cret"))
        self.assertFalse(gitlab._verify(s, b"", "wrong"))
        self.assertFalse(gitlab._verify(s, b"", ""))


class EmailSourceTests(unittest.TestCase):
    def build(self, raw: str):
        return email.message_from_string(raw)

    def test_plain_text_body_and_metadata(self):
        raw = ("From: Alice <alice@example.com>\r\nTo: bob@example.com\r\n"
               "Subject: Weekly status update\r\nMessage-ID: <m1@example.com>\r\n"
               "Date: Mon, 30 Nov 2026 10:00:00 +0000\r\n\r\nAll good, FYI.")
        ev = event_from_message(self.build(raw), "7")
        self.assertEqual(ev.source, "email")
        self.assertEqual(ev.title, "Weekly status update")
        self.assertIn("All good", ev.body)
        self.assertEqual(ev.event_id, "<m1@example.com>")
        self.assertEqual(ev.actor, "Alice <alice@example.com>")

    def test_reply_and_noreply_classification(self):
        reply = self.build("Subject: Re: hello\r\n\r\nbody")
        self.assertEqual(event_from_message(reply, "1").kind, "email_reply")
        noreply = self.build("From: no-reply@x.com\r\nSubject: notice\r\n\r\nbody")
        self.assertEqual(event_from_message(noreply, "2").kind, "email_notification")

    def test_html_only_mail_is_detagged(self):
        raw = ("Subject: html\r\nMIME-Version: 1.0\r\n"
               "Content-Type: text/html; charset=utf-8\r\n\r\n"
               "<html><body><p>Hello <b>world</b></p></body></html>")
        ev = event_from_message(self.build(raw), "3")
        self.assertIn("Hello", ev.body)
        self.assertNotIn("<b>", ev.body)

    def test_missing_subject_gets_placeholder(self):
        ev = event_from_message(self.build("From: a@b.c\r\n\r\nbody"), "4")
        self.assertEqual(ev.title, "(no subject)")


class DedupeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_first_seen_false_then_true(self):
        store = DedupeStore(Path(self.tmp) / "a.json", ttl_seconds=3600)
        self.assertFalse(store.seen_or_add("k"))
        self.assertTrue(store.seen_or_add("k"))

    def test_persists_across_instances(self):
        path = Path(self.tmp) / "b.json"
        DedupeStore(path, 3600).seen_or_add("k")
        self.assertTrue(DedupeStore(path, 3600).seen_or_add("k"))

    def test_expired_entries_are_dropped(self):
        store = DedupeStore(Path(self.tmp) / "c.json", ttl_seconds=-1)
        store.seen_or_add("k")
        self.assertFalse(store.seen_or_add("k"))

    def test_corrupt_file_is_tolerated(self):
        path = Path(self.tmp) / "d.json"
        path.write_text("{not json", encoding="utf-8")
        self.assertFalse(DedupeStore(path, 3600).seen_or_add("k"))


class TopologyTests(unittest.TestCase):
    def test_routing_keys(self):
        self.assertEqual(topology.raw_key("gitlab", "issue"), "raw.gitlab.issue")
        self.assertEqual(topology.raw_key("email"), "raw.email")
        self.assertEqual(topology.normalized_key("email", "email"), "normalized.email.email")
        self.assertEqual(topology.task_key("claude", "issue"), "task.worker.claude.issue")
        self.assertEqual(topology.task_key("command"), "task.worker.command")

    def test_plan_covers_all_queues_and_bindings(self):
        plan = topology.QueuePlan()
        for q in plan.queues:
            self.assertIn(q, topology.QUEUE_ARGUMENTS)
        for exchange, _rk, queue in plan.bindings:
            self.assertIn(queue, plan.queues)
            self.assertIn(exchange, plan.topic_exchanges + plan.direct_exchanges + plan.fanout_exchanges)

    def test_dead_letter_queue_has_no_dlx(self):
        self.assertNotIn("x-dead-letter-exchange", topology.QUEUE_ARGUMENTS[topology.Q_DEAD_LETTER])

    def test_task_bindings_route_by_model(self):
        pairs = {(ex, rk, q) for ex, rk, q in topology.BINDINGS}
        self.assertIn((topology.EX_TASKS, "task.worker.claude.#", topology.Q_WORKER_SMART), pairs)
        self.assertIn((topology.EX_TASKS, "task.worker.command.#", topology.Q_WORKER_FAST), pairs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
