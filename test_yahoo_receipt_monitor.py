import inspect
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from apple_mail_inventory import CATEGORIES
from yahoo_batch import SCHEMA
from yahoo_receipt_monitor import local_inventory, read_local_index, summarize, verify_due


class YahooReceiptMonitorTest(unittest.TestCase):
    def test_receipt_flags_and_absence_never_change_confirmed_server_history(self):
        batches = [("newsletter", 1, "server_confirmed_with_local_flag_discrepancy", [[1, 7], [2, 8]], "")]
        result = summarize(batches, {7: [(CATEGORIES[8], 1, 0, 0)]})[0]
        self.assertEqual((result["local_destination"], result["outside_visible_scope"], result["local_flag_differences"]),
                         (1, 1, 1))
        self.assertEqual(result["recorded_status"], "server_confirmed_with_local_flag_discrepancy")

    def test_blocked_background_index_reports_unobserved_without_losing_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            _, locations, status = read_local_index(Path(directory) / "unavailable", "account", {7})
        self.assertEqual(status, "index_cannot_open")
        batch = [("newsletter", 1, "server_confirmed_with_local_flag_discrepancy", [(1, 7)], "")]
        receipt = summarize(batch, locations)[0]
        self.assertEqual(receipt["local_identity_unobserved"], 1)
        self.assertNotIn("outside_visible_scope", receipt)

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

    def test_background_monitor_owns_no_applescript_path(self):
        import hashlib
        import yahoo_receipt_monitor as monitor
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            index = root / "index"
            with sqlite3.connect(index) as db:
                db.executescript("""
                    CREATE TABLE mailboxes (url);
                    CREATE TABLE messages (mailbox, global_message_id, read, flagged, is_urgent, deleted);
                    INSERT INTO mailboxes VALUES ('imap://yahoo-fixture/INBOX'), ('imap://other/INBOX');
                    INSERT INTO messages VALUES (1,7,0,0,0,0), (1,8,1,0,0,0), (2,9,0,0,0,0);
                """)
            pin = hashlib.sha256(b"yahoo-fixture").hexdigest()
            with patch.object(monitor, "state_directory", return_value=root), \
                    patch("subprocess.run", side_effect=AssertionError("must not launch Apple Mail")) as child:
                if "account_pin" not in inspect.signature(monitor.run).parameters:
                    monitor.run()  # Old entry reaches AppleScript; the test must fail there.
                result = monitor.run(account_pin=pin, index_path=index)
                self.assertEqual(result["folders"]["INBOX"], {
                    "local_index_messages": 2, "local_index_unread": 1})
                self.assertEqual(result["independent_server"]["status"], "independent_connection_unavailable")
                with self.assertRaisesRegex(monitor.InventoryError, "pinned account"):
                    monitor.run(account_pin="f" * 64, index_path=index)
                child.assert_not_called()
