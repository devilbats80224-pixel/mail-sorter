"""Regressions for visible Yahoo folder routing and independent receipts."""
import sqlite3
import unittest
from contextlib import nullcontext
from unittest.mock import patch

import yahoo_route as routes


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.github = (1, 12, 100, 0, 1, 1, "notifications@github.com",
                       "[owner/project] Run failed: CI checks")
        self.candidate = routes.plan_rows([self.github], {1: 99})[0]
        self.proof = {"source": [self.candidate[3:6]], "destination": []}
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(routes.SCHEMA)

    def test_important_unread_starred_github_goes_to_04_through_native_move(self):
        self.assertEqual(self.candidate[2:3] + self.candidate[4:], (4, 1, 1, 1))
        with (patch.object(routes, "state", return_value=nullcontext(self.db)),
              patch.object(routes, "inventory", return_value=("yahoo", [self.github], [], {1: 99})),
              patch.object(routes, "native_route") as native):
            result = routes.route(4, 1, self.proof, apply=True)
            self.assertEqual(result["status"], "prepared")
            self.assertEqual([call.kwargs["apply"] for call in native.call_args_list], [False, True])
            self.assertEqual(native.call_args.args[1:], (4, [self.candidate]))
            with self.assertRaises(routes.InventoryError):
                routes.route(4, 1, self.proof, apply=True)

    def test_confirmation_checks_folder_and_preserves_flags(self):
        self.assertFalse(routes.server_confirmed([self.candidate], self.proof))
        self.assertFalse(routes.server_confirmed([self.candidate], {
            "source": [], "destination": [(self.candidate[3], 0, 1)]}))
        self.assertTrue(routes.server_confirmed([self.candidate], {
            "source": [], "destination": [self.candidate[3:6]]}))

    def test_unknown_goes_to_12_and_duplicates_fail_closed(self):
        unknown = (2, 13, 200, 1, 0, 0, "user@example.com", "Something")
        self.assertEqual(routes.plan_rows([unknown], {2: 13})[0][2], 12)
        self.assertEqual(routes.plan_rows([unknown, (3, *unknown[1:])], {2: 13, 3: 14}), [])
        with self.assertRaises(routes.InventoryError):
            routes.check_before([unknown], [], [], {"source": [], "destination": []})
        for category in (9, 10):
            with self.assertRaises(routes.InventoryError):
                routes.route(category, 1, {}, apply=True)
