from unittest import TestCase
from unittest.mock import Mock, patch

from yahoo_server_receipt import ReadLimit, verify_messages


def record(message_id, flags=b"", uid=b"47"):
    return ("OK", [(b"1 (UID " + uid + b" FLAGS (" + flags + b") BODY[HEADER.FIELDS (MESSAGE-ID)] {40}",
                    b"Message-ID: " + message_id + b"\r\n\r\n"), b")"])


class YahooServerReceiptTest(TestCase):
    def test_reads_both_folders_and_requires_exact_headers(self):
        connection = Mock(host="imap.mail.yahoo.com")
        folder_rows = [(b"INBOX", "INBOX", False), (b"Promo", "Promotions", False)]
        connection.uid.side_effect = [("OK", [b""]), ("OK", [b""]),
                                      ("OK", [b"47"]), record(b"<move@example.invalid>"),
                                      ("OK", [b"47"]), record(b"<different@example.invalid>", b"\\Seen")]
        with patch("yahoo_server_receipt.mailboxes", return_value=folder_rows), \
                patch("yahoo_server_receipt.examine", return_value=(7, 48, 1)) as examine, \
                patch("yahoo_server_receipt.number_response", return_value=7):
            result = verify_messages(connection, "Promotions", ["<move@example.invalid>", "<other@example.invalid>"])
        self.assertEqual(result["confirmed"], {"<move@example.invalid>"})
        self.assertEqual(result["unknown"], {"<other@example.invalid>"})
        self.assertEqual([args.args[1] for args in examine.call_args_list], [b"INBOX", b"Promo"])
        for args in connection.uid.call_args_list:
            if args.args[0] == "FETCH":
                self.assertIn("BODY.PEEK", args.args[2])

    def test_server_rate_limit_is_preserved(self):
        connection = Mock(host="imap.mail.yahoo.com")
        connection.uid.return_value = "NO", [b"[LIMIT] Rate limit"]
        with patch("yahoo_server_receipt.mailboxes", return_value=[
            (b"INBOX", "INBOX", False), (b"Promo", "Promotions", False)
        ]), patch("yahoo_server_receipt.examine", return_value=(7, 48, 1)):
            with self.assertRaises(ReadLimit):
                verify_messages(connection, "Promotions", ["<move@example.invalid>"])
