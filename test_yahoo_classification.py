import sqlite3
import unittest
from unittest.mock import patch

from apple_mail_inventory import InventoryError
from yahoo_classification import SCHEMA, classify, inventory_headers, record
from yahoo_reviewed_templates import classify_excerpt


class YahooClassificationTest(unittest.TestCase):
    def test_manually_removed_or_moved_mail_leaves_only_the_live_queue(self):
        first = (1, "a", 1, False, False, False, "sender@example.invalid", "unknown A")
        second = (2, "b", 2, False, False, False, "sender@example.invalid", "unknown B")
        with sqlite3.connect(":memory:") as db:
            db.executescript(SCHEMA)
            record(db, "account", "INBOX", [first, second])
            result = record(db, "account", "INBOX", [second])
            self.assertEqual(result["excluded_pending_outside_inbox"], 1)
            self.assertEqual(result["pending"], 1)
            self.assertEqual(result["new"], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM yahoo_header_decisions").fetchone(), (2,))
            self.assertEqual(db.execute("SELECT mail_id FROM yahoo_inbox_pending").fetchall(), [(2,)])
            returned = record(db, "account", "INBOX", [first, second])
            self.assertEqual((returned["new"], returned["pending"]), (0, 2))

    def test_incomplete_index_does_not_evict_pending_mail_outside_the_intersection(self):
        rows = [(i, str(i), i, False, False, False, "sender@example.invalid", "unknown") for i in (1, 2)]
        with sqlite3.connect(":memory:") as db:
            db.executescript(SCHEMA)
            record(db, "account", "INBOX", rows)
            result = record(db, "account", "INBOX", rows[1:], complete_snapshot=False)
            self.assertEqual(result["excluded_pending_outside_inbox"], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM yahoo_inbox_pending").fetchone(), (2,))
    def test_excerpt_requires_supported_purpose_and_preserves_ambiguous_actions(self):
        self.assertEqual(classify_excerpt("offers@pinkoi.com", "一起來看看", "本週優惠，立即選購"), 10)
        self.assertEqual(classify_excerpt("offers@pinkoi.com", "一起來看看", "本週優惠，立即選購。退款進度已更新"), 12)
        self.assertEqual(classify_excerpt("offers@pinkoi.com.example.invalid", "一起來看看", "本週優惠，立即選購"), 12)
        self.assertEqual(classify_excerpt("editor@vogue.com.tw", "本週專欄", "編輯推薦，閱讀全文。"), 9)
    def test_reviewed_groups_distinguish_editorial_billing_and_bids(self):
        self.assertEqual(classify("editor@daily.techbang.com", "科技新訊｜電腦開箱｜相機評測"), 9)
        self.assertEqual(classify("store@email.apple.com", "您的 Apple 開立發票通知"), 7)
        self.assertEqual(classify("store@email.apple.com", "訂閱項目已確認"), 8)
        self.assertEqual(classify("notice@rutenmail.com.tw", "露露通有訊息，等待回覆!"), 6)
        self.assertEqual(classify("notice@rutenmail.com.tw", "美國eBay送您限量折扣碼!現折$99"), 10)
        self.assertEqual(classify("notice@rutenmail.com.tw", "訂單取消，請查收限量折扣碼"), 12)
        self.assertEqual(classify("notice@rutenmail.com.tw.example.invalid", "美國eBay送您限量折扣碼!現折$99"), 12)

    def test_new_template_revision_revisits_only_pending_rows(self):
        sample = [(1, "stable", 100, False, False, False, "a@example.invalid", "unknown"),
                  (2, "other", 99, False, False, False, "b@example.invalid", "登入異常")]
        with sqlite3.connect(":memory:") as state:
            state.executescript(SCHEMA)
            self.assertEqual(record(state, "account", "INBOX", sample)["pending"], 1)
            with patch("yahoo_classification.REVISION", "next"), \
                    patch("yahoo_classification.classify", return_value=9) as classify:
                result = record(state, "account", "INBOX", sample)
            self.assertEqual(result["new"], 0)
            self.assertEqual(result["resolved_pending"], 1)
            self.assertEqual(result["categories"][5], 1)
            self.assertEqual(result["categories"][9], 1)
            classify.assert_called_once_with("a@example.invalid", "unknown")

    def test_local_id_changed_by_sync_reuses_stable_identity_with_same_headers(self):
        first = [(1, "uid1", 100, False, False, False, "shop@example.invalid", "限時優惠")]
        second = [(2, "uid2", 100, False, False, False, "shop@example.invalid", "限時優惠")]
        with sqlite3.connect(":memory:") as state:
            state.executescript(SCHEMA)
            record(state, "account", "INBOX", first, {1: 700})
            with patch("yahoo_classification.classify", side_effect=AssertionError("duplicate classification")):
                result = record(state, "account", "INBOX", second, {2: 700})
        self.assertEqual(result["new"], 0)
        self.assertEqual(result["reused_identity"], 1)
        self.assertEqual(result["categories"][10], 1)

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
