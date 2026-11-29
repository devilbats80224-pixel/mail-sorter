from contextlib import nullcontext
import imaplib
import unittest
from unittest.mock import patch

from apple_mail_inventory import CATEGORIES
from mail_inventory import HOST, InventoryError, number_response
from yahoo_imap_move import guarded_move
from yahoo_oauth import SCOPES

IDENTIFIER = "<fixture@example.invalid>"
FLAGS = frozenset({b"\\flagged", b"$important"})
DESTINATION = CATEGORIES[3]


class Wire:
    host = HOST

    def __init__(self, events):
        self.events = events

    def capability(self):
        return "OK", [b"IMAP4rev1 MOVE"]

    def select(self, folder, *, readonly):
        return "OK", [b"1"]

    def response(self, name):
        return name, [b"7"]

    def uid(self, command, ids, fields):
        return "OK", [b"1 (UID 42 FLAGS (\\Flagged $Important))"]

    def xatom(self, *args):
        self.events.append(args)
        raise imaplib.IMAP4.abort("response lost")

    def logout(self):
        self.events.append("logout")


class MoveTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.receipt = None

    def record_intent(self, intent):
        self.events.append("intent")
        self.assertEqual(intent.flags, {IDENTIFIER: FLAGS})

    def record_receipt(self, outcomes):
        self.receipt = outcomes

    def move(self, target_flags=FLAGS, **options):
        source_before = {IDENTIFIER: (42, FLAGS)}
        target_after = {IDENTIFIER: (77, target_flags)}
        with (patch("yahoo_imap_move.select_folders", return_value=(b"INBOX", b"target")),
              patch("yahoo_imap_move.message_evidence",
                    side_effect=[(7, {}), (7, source_before), (7, {}), (12, target_after)])):
            return guarded_move(lambda: Wire(self.events), lambda: Wire(self.events), DESTINATION,
                                [IDENTIFIER], scopes=options.get("scopes", SCOPES),
                                lease=nullcontext(self), held_folders=options.get("held", set()))

    def test_lost_move_response_independently_confirmed_without_retry(self):
        self.assertEqual(self.move(), {IDENTIFIER: "confirmed"})
        self.assertEqual(self.events, ["intent", ("UID", "MOVE", "42", b'"target"'), "logout", "logout"])
        self.assertEqual(self.receipt, {IDENTIFIER: "confirmed"})

    def test_flag_regression_remains_unconfirmed(self):
        self.assertEqual(self.move(frozenset({b"\\seen"})), {IDENTIFIER: "unknown"})

    def test_missing_scope_or_hold_prevents_connection_and_writes(self):
        for options in ({"scopes": {"mail-r"}}, {"held": {DESTINATION}}):
            with self.assertRaises(InventoryError):
                self.move(**options)
        self.assertEqual(self.events, [])

    def test_imaplib_response_epoch_remains_available_for_readback(self):
        connection = object.__new__(imaplib.IMAP4)
        connection.untagged_responses = {"UIDVALIDITY": [b"7"]}
        self.assertEqual(number_response(connection, "UIDVALIDITY"), 7)
        self.assertEqual(number_response(connection, "UIDVALIDITY"), 7)
