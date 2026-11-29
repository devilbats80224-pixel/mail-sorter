"""Gmail API safety tests with no live endpoints."""

import json
import unittest
from urllib.parse import urlsplit

from gmail_api import Gmail, GmailError


class GmailTests(unittest.TestCase):
    def test_mismatched_identity_stops_before_writes(self):
        with self.assertRaisesRegex(GmailError, "different account"):
            Gmail("owner@example.invalid", "fake", lambda _: {"emailAddress": "other@example.invalid"})

    def test_ambiguous_label_and_filter_writes_are_read_back(self):
        existing = []
        flags = {"INBOX", "UNREAD", "STARRED", "IMPORTANT"}
        updates = []

        def fixture(request):
            path = urlsplit(request.full_url).path.split("/users/me", 1)[1]
            if path == "/profile":
                return {"emailAddress": "owner@example.invalid"}
            if path == "/labels":
                return {"labels": [{"name": "category", "id": "Label_fake", "type": "user"}]}
            if path == "/messages/fake":
                return {"labelIds": sorted(flags)}
            if path == "/messages/batchModify":
                data = json.loads(request.data)
                self.assertEqual(set(data), {"ids", "addLabelIds"})
                flags.update(data["addLabelIds"])
                raise GmailError("simulated lost response")
            if path == "/settings/filters":
                if request.data:
                    updates.append(1)
                    existing.append({"id": "rule", **json.loads(request.data)})
                    raise GmailError("simulated lost response")
                return {"filter": existing}
            self.fail(path)

        gmail = Gmail("owner@example.invalid", "fake", fixture)
        gmail.label_batch(["fake"], "Label_fake")
        self.assertEqual(flags, {"INBOX", "UNREAD", "STARRED", "IMPORTANT", "Label_fake"})
        for _ in range(2):
            self.assertEqual(gmail.ensure_filter("sender@example.invalid", "Subject", "Label_fake")["id"], "rule")
        self.assertEqual(updates, [1])

    def test_reviewed_rule_reads_all_pages_then_backfills_and_creates_filter(self):
        from unittest.mock import Mock
        gmail = object.__new__(Gmail)
        gmail.search = Mock(return_value=iter([{"id": "a"}, {"id": "b"}]))
        message = {"payload": {"headers": [
            {"name": "From", "value": "Service <sender@example.invalid>"},
            {"name": "Subject", "value": "Your invoice"},
        ]}, "labelIds": ["UNREAD", "INBOX"]}
        gmail.metadata = Mock(side_effect=[message, {**message, "labelIds": ["Label_5"]}])
        gmail.ensure_filter = Mock(return_value={"id": "verified"})
        gmail.label_batch = Mock()
        result = gmail.publish_reviewed_rule("sender@example.invalid", "invoice", "Label_5", ["Label_5", "Label_6"])
        self.assertEqual(result, {"filter_id": "verified", "matched": 2, "backfilled": 1})
        gmail.label_batch.assert_called_once_with(["a"], "Label_5")
        self.assertNotIn("after:", gmail.search.call_args.args[0])

    def test_pending_rule_without_server_confirmation_is_not_reissued(self):
        from tempfile import TemporaryDirectory
        from cloud_runtime import State

        posted = []
        def fixture(request):
            path = urlsplit(request.full_url).path
            if path.endswith("/profile"):
                return {"emailAddress": "owner@example.invalid"}
            if path.endswith("/labels"):
                return {"labels": [{"name": "category", "id": "Label_fake", "type": "user"}]}
            if request.data:
                posted.append(1)
                raise GmailError("simulated indeterminate request")
            return {"filter": []}

        gmail = Gmail("owner@example.invalid", "fake", fixture)
        with TemporaryDirectory() as root:
            for _ in range(2):
                state = State(root)
                with self.assertRaises(GmailError):
                    gmail.ensure_filter("sender@example.invalid", "Subject", "Label_fake",
                                        permit_create=lambda: state.claim_rule_write("account", "template"))
        self.assertEqual(posted, [1])
