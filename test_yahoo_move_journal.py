from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mail_inventory import InventoryError
from yahoo_imap_move import MoveIntent
from yahoo_move_journal import move_lease


class MoveJournalTests(unittest.TestCase):
    def test_intent_survives_worker_exit_and_blocks_another_move_until_confirmed(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "moves.sqlite"
            identifier = "<fixture@example.invalid>"
            intent = MoveIntent("04 fixture folder", {identifier: frozenset({b"\\flagged"})})
            with move_lease(path) as journal:
                journal.record_intent(intent)
                with self.assertRaisesRegex(InventoryError, "worker is active"):
                    with move_lease(path):
                        self.fail("Locked writer entered")
            with self.assertRaisesRegex(InventoryError, "requires reconciliation"):
                with move_lease(path):
                    self.fail("Pending writer entered")
            with move_lease(path, reconcile=True) as journal:
                self.assertEqual(journal.pending(), intent)
                journal.record_receipt({identifier: "source_only"})
                self.assertEqual(journal.pending(), intent)
                journal.record_receipt({identifier: "confirmed"})
            with move_lease(path) as journal:
                self.assertIsNone(journal.pending())
