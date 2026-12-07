import hmac
import time
import unittest
from dataclasses import replace
from unittest.mock import Mock

from agent_hub.config import load_settings
from agent_hub.sources.gitlab import create_app


class SignedIngressTests(unittest.TestCase):
    def setUp(self):
        self.intake = Mock()
        self.intake.submit.return_value = True
        self.settings = replace(load_settings(), gitlab_secret="demo", webhook_signing_key="key",
                                webhook_per_minute=0)
        self.app = create_app(self.settings, self.intake).test_client()

    def post(self, stamp, body=b"{}", signed_body=b"{}"):
        signature = hmac.digest(b"key", str(stamp).encode() + b"." + signed_body, "sha256").hex()
        return self.app.post(self.settings.gitlab_webhook_path, data=body, content_type="application/json",
                             headers={"X-Gitlab-Token": "demo", "X-Hub-Timestamp": str(stamp),
                                      "X-Hub-Signature": signature, "X-Gitlab-Event-UUID": "demo-event"})

    def test_signed_event_keeps_source_id(self):
        self.assertEqual(self.post(int(time.time())).status_code, 202)
        self.assertEqual(self.intake.submit.call_args.args[0].event_id, "demo-event")

    def test_expired_and_changed_payload_rejected(self):
        self.assertEqual(self.post(int(time.time()) - 3600).status_code, 401)
        self.assertEqual(self.post(int(time.time()), b'{"title":"changed"}').status_code, 401)
        self.intake.submit.assert_not_called()

    def test_limit_and_metrics(self):
        self.app = create_app(replace(self.settings, webhook_per_minute=1), self.intake).test_client()
        self.assertEqual(self.post(int(time.time())).status_code, 202)
        self.assertEqual(self.post(int(time.time())).status_code, 429)
        self.assertIn(b'result="limited"} 1', self.app.get("/metrics").data)
