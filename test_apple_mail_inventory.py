import sqlite3
import subprocess
import unittest
from unittest.mock import patch

from apple_mail_inventory import CATEGORIES, SCHEMA, InventoryError, check_folders, preview, request, store_snapshot


class AppleMailInventoryTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)

    def test_snapshot_is_atomic_and_resumable(self):
        first = store_snapshot(self.db, "account", "INBOX", ["account", 3, [5, 2, 3]], 3)
        repeated = store_snapshot(self.db, "account", "INBOX", ["account", 3, [2, 3, 5]], 3)
        changed = store_snapshot(self.db, "account", "INBOX", ["account", 3, [9, 3, 5]], 3)
        self.assertTrue(first["new_membership_snapshot"])
        self.assertFalse(repeated["new_membership_snapshot"], "Equivalent memberships must reuse the checkpoint")
        self.assertTrue(changed["new_membership_snapshot"], "Same count can conceal membership changes")
        self.assertEqual(self.db.execute("SELECT count(*) FROM inventory").fetchone(), (4,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM snapshots").fetchone(), (2,))

    def test_partial_and_changed_scope_do_not_advance(self):
        for response in (["account", 3, [1, 2]], ["other", 2, [1, 2]], ["account", 2, [1, 1]]):
            with self.subTest(response=response), self.assertRaises(InventoryError):
                store_snapshot(self.db, "account", "INBOX", response, 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM snapshots").fetchone(), (0,))

    def test_only_exact_expected_folders_are_reported(self):
        result = check_folders([
            ["INBOX", 12, 5], [CATEGORIES[0], 1, 0], ["01 Example", 1, 1], ["Trash", 2, 2]
        ])
        self.assertEqual(list(result), ["INBOX", CATEGORIES[0]])
        with self.assertRaisesRegex(InventoryError, "Unreconciled"):
            check_folders([["INBOX", 4, 5]])

    def test_permission_denial_does_not_retry(self):
        failure = subprocess.CompletedProcess([], 1, "", "Mail (-1743)")
        with patch("apple_mail_inventory.subprocess.run", return_value=failure) as run:
            with self.assertRaisesRegex(InventoryError, "Automation permission"):
                request("folders")
            self.assertEqual(run.call_count, 1)

    def test_preview_leaves_flagged_and_importance_unverified_mail_ineligible(self):
        result = preview("account", 4, [
            "account", [1, 2, 3, 4], ["獨家優惠", "限時優惠", "重要付款通知及優惠", "旅遊情報"],
            ["offers@newsletter.trip.com"] * 4, [False] * 4, [False, True, False, False], [-1, 0, -1, -1],
        ])
        self.assertEqual(result["promotion_candidates"], 1)
        self.assertEqual(result["newsletter_candidates"], 1)
        self.assertEqual(result["protected_by_flag"], 1)
        self.assertEqual(result["unclassified"], 1)
        self.assertEqual(result["eligible_for_move"], 0)

    def test_retry_confirms_query_without_claiming_partial_result(self):
        success = subprocess.CompletedProcess([], 0, '["account",[]]', "")
        with patch("apple_mail_inventory.subprocess.run", side_effect=[
            subprocess.TimeoutExpired([], 50), success
        ]) as run, patch("apple_mail_inventory.time.sleep"):
            self.assertEqual(request("folders"), ["account", []])
            self.assertEqual(run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
