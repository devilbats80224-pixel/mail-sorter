from datetime import datetime, timezone
from contextlib import closing
import sqlite3
import unittest
from unittest.mock import Mock

from yahoo_daily import SCHEMA, due_slot, execute


class YahooDailyTest(unittest.TestCase):
    def test_partial_classification_remains_due_for_a_complete_observation(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(SCHEMA)
            now = datetime(2026, 11, 29, 2, tzinfo=timezone.utc)
            classify = Mock(side_effect=[{"complete_snapshot": False}, {"complete_snapshot": True}])
            self.assertEqual(execute(db, now, classify)["status"], "partial_observation")
            self.assertEqual(db.execute("SELECT count(*) FROM yahoo_daily_observations").fetchone(), (0,))
            self.assertEqual(execute(db, now, classify)["status"], "read_only_observation")
    def test_taipei_boundary(self):
        self.assertEqual(due_slot(datetime(2026, 11, 28, 23, 59, tzinfo=timezone.utc)), "2026-11-28")
        self.assertEqual(due_slot(datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc)), "2026-11-29")

    def test_failure_keeps_slot_open_then_success_is_not_repeated(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(SCHEMA)
            now = datetime(2026, 11, 29, 2, tzinfo=timezone.utc)
            classify = Mock(side_effect=[TimeoutError(), {"new": 1}])
            with self.assertRaises(TimeoutError):
                execute(db, now, classify)
            self.assertEqual(db.execute("SELECT count(*) FROM yahoo_daily_observations").fetchone(), (0,))
            self.assertEqual(execute(db, now, classify)["new"], 1)
            self.assertEqual(execute(db, now, classify)["status"], "already_observed")
            self.assertEqual(classify.call_count, 2)

    def test_after_missed_days_resumes_latest_due_slot(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(SCHEMA)
            classify = Mock(return_value={"new": 3})
            execute(db, datetime(2026, 11, 26, 0, tzinfo=timezone.utc), classify)
            resumed = execute(db, datetime(2026, 11, 29, 0, tzinfo=timezone.utc), classify)
            self.assertEqual(resumed["slot"], "2026-11-29")
            self.assertEqual(classify.call_count, 2)
