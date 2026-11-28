from datetime import datetime, timezone
import sqlite3
import unittest
from unittest.mock import patch

from apple_mail_inventory import CATEGORIES
from yahoo_batch import SCHEMA
from yahoo_receipt_monitor import local_inventory, summarize, verify_due


class YahooReceiptMonitorTest(unittest.TestCase):
    def test_receipt_flags_and_absence_never_change_confirmed_server_history(self):
        batches = [("newsletter", 1, "server_confirmed_with_local_flag_discrepancy", [[1, 7], [2, 8]], "")]
        result = summarize(batches, {7: [(CATEGORIES[8], 1, 0, 0)]})[0]
        self.assertEqual((result["local_destination"], result["outside_visible_scope"], result["local_flag_differences"]),
                         (1, 1, 1))
        self.assertEqual(result["recorded_status"], "server_confirmed_with_local_flag_discrepancy")

    def test_no_trash_or_other_accounts_enter_observations(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript("""
                CREATE TABLE mailboxes (url);
                CREATE TABLE messages (mailbox, global_message_id, read, flagged, is_urgent, deleted);
                INSERT INTO mailboxes VALUES ('imap://first/INBOX'), ('imap://first/Trash'),
                                             ('imap://second/INBOX');
                INSERT INTO messages VALUES (1,7,0,0,0,0), (2,8,0,0,0,0), (3,9,0,0,0,0), (1,10,0,0,0,1);
            """)
            counts, locations = local_inventory(db, "first", {7, 8, 9, 10})
        self.assertEqual(counts, {"INBOX": 1})
        self.assertEqual(set(locations), {7})

    def test_polling_waits_and_never_replays_an_old_batch(self):
        now = datetime(2026, 11, 28, 13, tzinfo=timezone.utc)
        batches = [("promotion", 1, "reverted", [], now.isoformat()),
                   ("promotion", 2, "prepared", [], now.isoformat())]
        with sqlite3.connect(":memory:") as db, patch("yahoo_receipt_monitor.confirm_batch") as verify:
            db.executescript(SCHEMA)
            self.assertEqual(verify_due(db, "account", batches, now, None)["status"],
                             "independent_connection_unavailable")
            self.assertEqual(verify_due(db, "account", batches, now, object())["status"],
                             "waiting_for_retry_window")
            verify.assert_not_called()
