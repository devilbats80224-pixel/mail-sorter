import sqlite3
import unittest
from unittest.mock import patch

from mail_inventory import InventoryError, SCHEMA, decode_flags, fetch_batch, mailbox_name, mailboxes, scan_folder


class FakeServer:
    def __init__(self):
        self.epoch = 7
        self.uids = {1, 3, 9}
        self.fetches = []

    def list(self):
        return "OK", [
            rb'(\HasNoChildren) "/" "09 &TqVT0HgEMDBONQ-"',
            rb'(\Trash) "/" "Trash"',
            rb'(\Junk) "/" "Bulk Mail"',
        ]

    def select(self, name, readonly):
        if not readonly:
            raise AssertionError("Expected readonly")
        return "OK", [str(len(self.uids)).encode()]

    def response(self, name):
        values = {"UIDVALIDITY": self.epoch, "UIDNEXT": self.next_uid}
        return name, [str(values[name]).encode()]

    @property
    def next_uid(self):
        return max({9, *self.uids}) + 1

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [b' '.join(str(i).encode() for i in sorted(self.uids))]
        if command == "FETCH":
            self.fetches.append(args[0])
            ids = set(map(int, args[0].split(","))) & self.uids
            return "OK", [f'1 (FLAGS (\\Seen) UID {i})'.encode() for i in sorted(ids)]
        raise AssertionError("Unexpected command: " + command)


class InventoryTest(unittest.TestCase):
    def setUp(self):
        self.database = sqlite3.connect(":memory:")
        self.addCleanup(self.database.close)
        self.database.executescript(SCHEMA)
        self.server = FakeServer()

    def test_resume_reuses_uids_and_scans_new_mail(self):
        first = scan_folder(self.server, self.database, b"Inbox")
        self.server.uids.add(15)
        second = scan_folder(self.server, self.database, b"Inbox")
        self.assertEqual((first["listed"], second["listed"]), (3, 4),
                         "Expected three initial and four current UIDs")
        self.assertEqual(self.server.fetches, ["1,3,9", "15"],
                         "Only the new UID should be fetched during resume")
        self.assertTrue(second["snapshot_reconciled"])

    def test_changed_epoch_preserves_old_ledger(self):
        scan_folder(self.server, self.database, b"Inbox")
        self.server.epoch += 1
        with self.assertRaisesRegex(InventoryError, "UIDVALIDITY changed"):
            scan_folder(self.server, self.database, b"Inbox")
        self.assertEqual(self.database.execute("SELECT DISTINCT epoch FROM message").fetchall(), [(7,)])

    def test_missing_uid_retries_without_claiming_completion(self):
        with patch.object(self.server, "uid", side_effect=[
            ("OK", []), ("OK", [b'1']), ("OK", []), ("OK", [b'1']), ("OK", []), ("OK", [b'1'])
        ]), patch("mail_inventory.time.sleep"):
            with self.assertRaisesRegex(InventoryError, "UID FETCH incomplete"):
                fetch_batch(self.server, [1])

    def test_gone_uid_is_reconciled(self):
        found, removed = fetch_batch(self.server, [2])
        self.assertEqual((found, removed), ({}, {2}))

    def test_flags_follow_uid_in_both_server_orders(self):
        self.assertEqual(decode_flags([rb'2 (UID 7 FLAGS (\Flagged))', rb'5 (FLAGS (\Seen) UID 8)'], {7, 8}),
                         {7: [r'\Flagged'], 8: [r'\Seen']})

    def test_list_skips_junk_and_trash_and_decodes_special_names(self):
        rows = list(mailboxes(self.server))
        self.assertEqual(rows[0][1], mailbox_name(rows[0][0]))
        self.assertEqual(mailbox_name(b"R&-D"), "R&D")
        self.assertEqual([excluded for _, _, excluded in rows], [False, True, True])


if __name__ == "__main__":
    unittest.main(verbosity=2)
