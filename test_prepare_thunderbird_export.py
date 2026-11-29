import unittest

from prepare_thunderbird_export import HOST, seed_preferences


class ThunderbirdExportProfileTest(unittest.TestCase):
    def test_inbound_profile_uses_yahoo_export_and_oauth(self):
        result = seed_preferences("fixture@ymail.com")
        self.assertEqual(result["mail.server.server1.hostname"], HOST)
        self.assertEqual(result["mail.server.server1.type"], "imap")
        self.assertEqual(result["mail.server.server1.authMethod"], 10)
        self.assertEqual(result["mail.server.server1.socketType"], 3)
        self.assertEqual(result["mail.server.server1.port"], 993)
        self.assertFalse(result["mailnews.mark_message_read.auto"])
        self.assertFalse(result["mail.server.server1.using_subscription"])
        self.assertFalse(any("smtp" in k or "password" in k for k in result))

    def test_rejects_non_yahoo_or_malformed_identity(self):
        for address in ("fixture@example.invalid", "fixture@aol.com", "not an email"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                seed_preferences(address)
