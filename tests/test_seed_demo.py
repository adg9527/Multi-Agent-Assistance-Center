"""Smoke tests for the demo seeder (bench/seed_demo.py)."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from agent_hub.config import load_settings
from agent_hub.management import Hub
from bench.seed_demo import seed


class SeedDemoTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()) / "management"
        base = load_settings()
        self.settings = replace(base, management_dir=self.root,
                               push_channels=(), push_email_enabled=False)

    def test_seed_populates_board_reports_outbox_and_incidents(self):
        created = seed(self.settings, reset=True)
        self.assertEqual(len(created["tasks"]), 3)
        self.assertEqual(len(created["reports"]), 5)

        hub = Hub(self.settings)
        board = hub.board.counts()
        self.assertEqual(board["open"], 3)
        self.assertEqual(board["plans"], 3)

        awaiting = hub.reports.awaiting()
        self.assertEqual(len(awaiting), 3)

        outbox = hub.outbox.stats()
        self.assertEqual(outbox, {"pending": 2, "sent": 2, "failed": 0})

        self.assertEqual(len(hub.incidents.list_open()), 1)
        self.assertIn("最近巡检", hub.status())

    def test_seed_reset_replaces_existing_state(self):
        seed(self.settings, reset=True)
        seed(self.settings, reset=True)
        hub = Hub(self.settings)
        self.assertEqual(hub.board.counts()["open"], 3)
        self.assertEqual(len(hub.reports.all()), 5)
        self.assertEqual(hub.outbox.stats(), {"pending": 2, "sent": 2, "failed": 0})


if __name__ == "__main__":
    unittest.main()
