from pathlib import Path
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from apple_mail_inventory import InventoryError
from yahoo_batch import SCHEMA, answer, confirm_batch, eligible, run, load_rate


def offer(mail_id, read=0, star=0, urgent=0, subject="美國eBay送您限量折扣碼!現折$90"):
    return (mail_id, 1, 2, read, star, urgent, "promo@rutenmail.com.tw", subject)


class YahooBatchTest(unittest.TestCase):
    def test_only_independent_receipt_raises_rate_and_uses_completion_time(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript(SCHEMA)
            started = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
            db.execute("INSERT INTO yahoo_move_batches VALUES (1,'test','[[1,33]]','local_confirmed',?)",
                       (started.isoformat(),))
            db.execute("INSERT INTO yahoo_move_server_keys VALUES (1,33,'<one@example.invalid>')")
            clock = iter((started + timedelta(seconds=35), started + timedelta(minutes=1)))
            with patch("yahoo_batch.verify_messages", return_value={
                "confirmed": {"<one@example.invalid>"}, "source_only": set(), "unknown": set(),
            }):
                receipt = confirm_batch(db, 1, object(), clock=lambda: next(clock))
            self.assertEqual(receipt["server_confirmed"], 1)
            self.assertEqual(receipt["server_messages_per_minute"], 1)
            self.assertEqual(load_rate(db, "test").size, 10)

    def test_150_local_success_then_rollback_keeps_yahoo_writes_blocked(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            identity = {i: 1000 + i for i in range(1, 151)}
            planned = list(identity.items())
            with sqlite3.connect(path / "apple-mail.sqlite3") as db:
                db.executescript(SCHEMA)
                for members in (planned[:50], planned[50:]):
                    self.assertEqual(answer(members, {}, {key: [(0, 0, 0)] for _, key in members})["local_confirmed"],
                                     len(members))
                    db.execute("INSERT INTO yahoo_move_batches(account,members,status,created) VALUES (?,?,?,?)",
                               (hashlib.sha256(b"account").hexdigest(), json.dumps(members),
                                "local_confirmed", "2026-11-28T19:00:00+08:00"))
            # The restored messages have different local row IDs. Their stable identities
            # return to the source unchanged, and there is no independent confirmation.
            restored = [offer(i + 200) for i in identity]
            new_ids = {i + 200: value for i, value in identity.items()}
            with patch("yahoo_batch.state_directory", return_value=path), \
                    patch("yahoo_batch.snapshot", return_value=("account", restored, [], new_ids)), \
                    patch("yahoo_batch.native_move") as move:
                checks = run("reconcile", 50)["checks"]
                self.assertEqual([item["local_source_only"] for item in checks], [50, 100])
                self.assertTrue(all(item["status"] == "reverted" and item["server_confirmed"] is None
                                    and item["read_or_protection_mismatch"] == 0 for item in checks))
                with self.assertRaisesRegex(InventoryError, "awaiting independent"):
                    run("apply", 4)
            move.assert_not_called()
            with sqlite3.connect(path / "apple-mail.sqlite3") as db:
                rate = load_rate(db, hashlib.sha256(b"account").hexdigest())
                self.assertEqual((rate.size, rate.failures), (2, 2))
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
