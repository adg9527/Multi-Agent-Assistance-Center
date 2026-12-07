import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from agent_hub.dedupe import DedupeStore
from agent_hub.events import Event
from agent_hub.intake import Intake


class PublishRetryTest(unittest.TestCase):
    def test_broker_failure_is_retryable_after_restart(self):
        event = Event("gitlab", "issue", "Review", "")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "seen.json"
            publisher = Mock()
            publisher.publish.side_effect = [OSError("broker offline"), None]
            with self.assertRaises(OSError):
                Intake(publisher, DedupeStore(path, 60)).submit(event)
            self.assertTrue(Intake(publisher, DedupeStore(path, 60)).submit(event))
            self.assertFalse(Intake(publisher, DedupeStore(path, 60)).submit(event))
            self.assertEqual(publisher.publish.call_count, 2)
