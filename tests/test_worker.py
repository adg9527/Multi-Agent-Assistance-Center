import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from agent_hub import topology
from agent_hub.config import load_settings
from agent_hub.events import Task
from agent_hub.stages.worker import build_handler, echo_handler


class WorkerBackendTests(unittest.TestCase):
    def setUp(self):
        self.settings = replace(
            load_settings(), worker_backend="openai", worker_timeout=12,
            smart_model_name="large", smart_model_base_url="https://smart.invalid/v1/",
            smart_model_api_key="example", fast_model_name="small",
            fast_model_base_url="https://fast.invalid/v1", fast_model_api_key="",
        )
        self.task = Task("id", {"title": "Review", "metadata": "private"}, {}, "queue", "command")

    def test_echo(self):
        settings = replace(self.settings, worker_backend="echo")
        self.assertIs(build_handler(settings, topology.MODEL_COMMAND), echo_handler)

    @patch("agent_hub.stages.worker.requests.post")
    def test_routes_and_limits_input(self, post):
        result = {"summary": "Review requested", "action": "Read the change", "needs_human": True}
        post.return_value.json.return_value = {"choices": [{"message": {"content": json.dumps(result)}}]}
        for tier, name, host, headers in (
            (topology.MODEL_CLAUDE, "large", "smart", {"Authorization": "Bearer example"}),
            (topology.MODEL_COMMAND, "small", "fast", {}),
        ):
            with self.subTest(tier=tier):
                self.assertEqual(build_handler(self.settings, tier)(self.task), result)
                args, kwargs = post.call_args
                self.assertEqual(args, (f"https://{host}.invalid/v1/chat/completions",))
                self.assertEqual(kwargs["json"]["model"], name)
                self.assertEqual(kwargs["timeout"], 12)
                self.assertEqual(kwargs["headers"], headers)
                event = json.loads(kwargs["json"]["messages"][1]["content"])
                self.assertEqual(event["title"], "Review")
                self.assertNotIn("metadata", event)

    @patch("agent_hub.stages.worker.requests.post")
    def test_rejects_string_boolean(self, post):
        post.return_value.json.return_value = {"choices": [{"message": {"content": '{"needs_human":"false"}'}}]}
        with self.assertRaisesRegex(ValueError, "boolean"):
            build_handler(self.settings, topology.MODEL_COMMAND)(self.task)

    @patch("agent_hub.stages.worker.requests.post")
    def test_passes_provider_usage_through(self, post):
        result = {"summary": "Review requested", "action": "Read the change", "needs_human": False}
        post.return_value.json.return_value = {
            "choices": [{"message": {"content": json.dumps(result)}}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42},
        }
        output = build_handler(self.settings, topology.MODEL_COMMAND)(self.task)
        self.assertEqual(output["usage"], {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42})

    @patch("agent_hub.stages.worker.requests.post")
    def test_omits_invalid_usage(self, post):
        result = {"summary": "ok", "action": "none", "needs_human": False}
        post.return_value.json.return_value = {
            "choices": [{"message": {"content": json.dumps(result)}}],
            "usage": {"prompt_tokens": "30"},
        }
        self.assertNotIn("usage", build_handler(self.settings, topology.MODEL_COMMAND)(self.task))
