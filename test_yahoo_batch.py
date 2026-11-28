from pathlib import Path
import hashlib
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from apple_mail_inventory import InventoryError
from yahoo_batch import SCHEMA, answer, eligible, run


def offer(mail_id, read=0, star=0, urgent=0, subject="美國eBay送您限量折扣碼!現折$90"):
    return (mail_id, 1, 2, read, star, urgent, "promo@rutenmail.com.tw", subject)


class YahooBatchTest(unittest.TestCase):
    def test_distinct_identities_survive_duplicate_subject_and_protection_is_required(self):
        headers = [offer(1), offer(2), offer(3, star=1), offer(4, urgent=1), offer(5, read=1),
                   offer(6, subject="退款通知與折扣碼"), offer(7), offer(8), offer(9)]
        identities = {i: 100 + i for i in range(1, 10)}
        identities[7] = identities[8]
        self.assertEqual(eligible(headers, identities, {109}), [(1, 101), (2, 102)])

    def test_partial_and_unknown_moves_are_distinct_from_success(self):
        evidence = answer([(1, 11), (2, 12), (3, 13), (4, 14)],
                          {12: [(0, 0, 0)], 13: [(0, 0, 0)]},
                          {11: [(0, 0, 0)], 13: [(0, 0, 0)], 14: [(1, 0, 0)]})
        self.assertEqual(evidence["local_confirmed"], 1)
        self.assertEqual(evidence["local_source_only"], 1)
        self.assertEqual(evidence["unknown"], 2)
        self.assertEqual(evidence["read_or_protection_mismatch"], 1)
        self.assertIsNone(evidence["server_confirmed"])
        self.assertEqual(answer([(1, 11)], {11: [(1, 0, 0)]}, {})["read_or_protection_mismatch"], 1)

    def test_reverted_destination_blocks_further_apply_but_allows_planning(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            with sqlite3.connect(path / "apple-mail.sqlite3") as db:
                db.executescript(SCHEMA)
                db.execute(
                    "INSERT INTO yahoo_move_batches(account,members,status,created) VALUES (?,?,?,?)",
                    (hashlib.sha256(b"account").hexdigest(), json.dumps([[1, 101]]),
                     "local_confirmed", "2026-11-28"),
                )
            headers = [offer(i) for i in range(1, 51)]
            keys = {i: i + 100 for i in range(1, 51)}
            with patch("yahoo_batch.state_directory", return_value=path), \
                    patch("yahoo_batch.snapshot", return_value=("account", headers, [], keys)), \
                    patch("yahoo_batch.native_move") as native_move:
                self.assertEqual(run("reconcile", 50)["checks"][0]["status"], "reverted")
                self.assertEqual(run("plan", 50)["capacity"], 50)
                with self.assertRaisesRegex(InventoryError, "awaiting independent"):
                    run("apply", 50)
            native_move.assert_not_called()
