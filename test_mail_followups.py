import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from cloud_runtime import State
from mail_followups import followup, local_category, send_notice


class FollowupTests(unittest.TestCase):
    def test_deadline_is_explicit_and_no_body_is_stored(self):
        result = followup("bank@example.invalid", "Bank statement", 2, ["02"],
                          received=1795932000000, excerpt="Please pay by 2026-12-06. Private detail.")
        self.assertEqual(result["deadline"], "2026-12-06")
        self.assertTrue(result["time"].endswith("+00:00"))
        self.assertNotIn("Private", str(result))
        self.assertIsNone(followup("sender", "Receipt 2026-12-06", 7, [])["deadline"])

    def test_local_model_input_contains_only_subject_and_domain(self):
        def request(req):
            self.assertEqual(req.full_url, "http://127.0.0.1:11434/api/chat")
            params = json.loads(req.data)
            self.assertEqual(json.loads(params["messages"][1]["content"]),
                             {"sender_domain": "example.invalid", "subject": "Synthetic invoice"})
            return b'{"message":{"content":"{\\"category\\":7}"}}'

        self.assertEqual(local_category("gemma4:e4b", "name@example.invalid", "Synthetic invoice",
                                        request=request), 7)
        self.assertIsNone(local_category("private-cloud", "name@example.invalid", "Synthetic invoice",
                                        request=request))

    def test_notice_is_generic_and_not_sent_again_after_restart(self):
        class Response:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                pass

        calls = []
        def publish(request, timeout):
            calls.append(json.loads(request.data))
            self.assertEqual(request.full_url, "https://push.example.invalid/")
            return Response()

        options = {"topic": "https://push.example.invalid/private",
                   "summary_url": "https://mail.example.invalid/summary", "token": "synthetic"}
        with TemporaryDirectory() as root:
            for _ in range(2):
                State(Path(root)).post_notice(options, "2026-11-30",
                    lambda options, slot: send_notice(options, slot, open_response=publish))
        self.assertEqual(len(calls), 1)
        self.assertEqual(set(calls[0]), {"topic", "title", "message", "click"})
        self.assertNotIn("synthetic", str(calls[0]))
