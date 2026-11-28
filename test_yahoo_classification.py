import sqlite3
import unittest

from apple_mail_inventory import InventoryError
from yahoo_classification import SCHEMA, classify, inventory_headers, record


class YahooClassificationTest(unittest.TestCase):
    def test_one_sender_can_be_financial_security_or_marketing(self):
        sender = "bank@example.invalid"
        self.assertEqual(classify(sender, "轉帳成功通知"), 2)
        self.assertEqual(classify(sender, "登入異常通知"), 5)
        self.assertEqual(classify(sender, "限時貸款優惠"), 10)
        self.assertEqual(classify(sender, "登入異常通知與限時貸款優惠"), 12)

    def test_travel_offer_cannot_override_an_operational_subject(self):
        sender = "offers@newsletter.trip.com"
        self.assertEqual(classify(sender, "您的航班即將登機，機票限時優惠"), 12)
        self.assertEqual(classify(sender, "您的訂單確認及優惠碼"), 12)
        self.assertEqual(classify(sender, "春季旅展，飯店五折起"), 10)

    def test_existing_ids_are_reused_and_stars_are_refreshed(self):
        with sqlite3.connect(":memory:") as state:
            state.executescript(SCHEMA)
            sample = [(1, "stable", 100, False, False, False, "offers@example.invalid", "限時優惠")]
            first = record(state, "account", "INBOX", sample)
            changed = [(1, "stable", 100, False, True, False, "offers@example.invalid", "限時優惠"),
                       (2, "other", 90, False, False, False, "jobs@example.invalid", "面試邀請")]
            second = record(state, "account", "INBOX", changed)
            self.assertEqual(first["new"], 1)
            self.assertEqual(second["new"], 1)
            self.assertEqual(second["flagged"], 1)
            self.assertEqual(second["categories"][1], 1)
            self.assertEqual(second["categories"][10], 1)
            self.assertEqual(second["eligible_for_move"], 0)

    def test_requires_exact_mail_account_and_current_ids(self):
        with sqlite3.connect(":memory:") as index:
            index.executescript("""
                CREATE TABLE mailboxes (url, total_count);
                CREATE TABLE messages
                    (mailbox, remote_id, date_received, read, flagged, deleted, is_urgent, sender, subject);
                CREATE TABLE addresses (address);
                CREATE TABLE subjects (subject);
                INSERT INTO mailboxes VALUES ('imap://other/INBOX', 1), ('imap://account/INBOX', 1);
                INSERT INTO messages VALUES (2, '1', 100, 0, 0, 0, 0, NULL, NULL);
            """)
            self.assertEqual(len(inventory_headers(index, "account", "INBOX", [1])), 1)
            with self.assertRaises(InventoryError):
                inventory_headers(index, "account", "INBOX", [2])
