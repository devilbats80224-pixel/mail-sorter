from base64 import b64encode
from datetime import datetime
from http.client import HTTPSConnection
from http.server import HTTPServer
import json
from pathlib import Path
import ssl
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

from cloud_runtime import State, TokenStore, access, handler, run_once, yahoo_daily
from mail_inventory import HOST
from yahoo_oauth import OAuthError, YahooOAuth

KEY = "Basic " + b64encode(b"owner:fixture-password-only").decode()
TAIPEI = ZoneInfo("Asia/Taipei")


class CloudTests(unittest.TestCase):
    def test_real_https_callback_replay_refresh_and_daily_restart(self):
        with TemporaryDirectory() as root:
            root = Path(root)
            state = State(root / "db")
            now = [100.0]
            attempts = []

            def post(request):
                grant = parse_qs(request.data.decode())["grant_type"][0]
                attempts.append(grant)
                return json.dumps({"token_type": "Bearer", "expires_in": 180,
                                   "access_token": "fixture-access", "refresh_token": f"fixture-{len(attempts)}",
                                   "scope": "mail-r mail-w"}).encode()

            def flow(instance, origin):
                return YahooOAuth("fixture-id", "fixture-secret", origin + "/oauth/yahoo/callback",
                                  TokenStore(instance, "yahoo"), post=post, clock=lambda: now[0])

            cert, key = root / "cert.pem", root / "key.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                            "-keyout", str(key), "-out", str(cert)],
                           check=True, capture_output=True)
            listener = HTTPServer(("127.0.0.1", 0), handler(state, {}, KEY))
            origin = f"https://localhost:{listener.server_port}"
            oauth = flow(state, origin)
            listener.RequestHandlerClass = handler(state, {"yahoo": oauth}, KEY, clock=lambda: now[0])
            server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_tls.load_cert_chain(cert, key)
            listener.socket = server_tls.wrap_socket(listener.socket, server_side=True)
            worker = Thread(target=listener.serve_forever, daemon=True)
            worker.start()

            def call(path, headers=None):
                with self.subTest(path=path.split("?")[0]):
                    connection = HTTPSConnection("localhost", listener.server_port,
                                                 context=ssl.create_default_context(cafile=str(cert)), timeout=3)
                    try:
                        connection.request("GET", path, headers=headers or {})
                        response = connection.getresponse()
                        response.read()
                        return response.status, dict(response.getheaders())
                    finally:
                        connection.close()

            try:
                self.assertEqual(call("/oauth/yahoo/start")[0], 401)
                status, response = call("/oauth/yahoo/start", {"Authorization": KEY})
                self.assertEqual(status, 303)
                nonce = parse_qs(urlsplit(response["Location"]).query)["state"][0]
                cookie = {"Cookie": response["Set-Cookie"].split(";", 1)[0]}
                callback = "/oauth/yahoo/callback?" + urlencode({"state": nonce, "code": "fixture"})
                self.assertEqual(call(callback)[0], 400)
                self.assertEqual(call(callback, cookie)[0], 200)
                self.assertEqual(call(callback, cookie)[0], 400)

                _, response = call("/oauth/yahoo/start", {"Authorization": KEY})
                nonce = parse_qs(urlsplit(response["Location"]).query)["state"][0]
                cookie = {"Cookie": response["Set-Cookie"].split(";", 1)[0]}
                now[0] += 601
                expired = "/oauth/yahoo/callback?" + urlencode({"state": nonce, "code": "fixture"})
                self.assertEqual(call(expired, cookie)[0], 400)
            finally:
                listener.shutdown()
                listener.server_close()
                worker.join()

            restarted = State(root / "db")
            resumed = flow(restarted, origin)
            self.assertEqual(access(resumed).refresh, "fixture-2")
            self.assertEqual(access(resumed).refresh, "fixture-2")
            self.assertEqual(attempts, ["authorization_code", "refresh_token"])
            when = datetime(2026, 11, 29, 8, tzinfo=TAIPEI)
            config = {"accounts": {"yahoo": {"provider": "yahoo"}}}
            self.assertEqual(run_once(restarted, {"yahoo": resumed}, config, now=when,
                                      yahoo_job=lambda *args: {"followups_by_folder": {"04": 1}}),
                             {"yahoo": "observed"})
            self.assertEqual(run_once(State(root / "db"), {"yahoo": resumed}, config, now=when,
                                      yahoo_job=lambda *args: self.fail("slot repeated")),
                             {"yahoo": "already_observed"})

    def test_refresh_transport_failure_never_reuses_potentially_rotated_token(self):
        from yahoo_oauth import Tokens
        with TemporaryDirectory() as root:
            state = State(root)
            store = TokenStore(state, "yahoo")
            store.save(Tokens("fixture", "fixture-refresh", 0, frozenset({"mail-r"})))
            calls = []

            def fail(request):
                calls.append(1)
                raise OSError

            def flow(vault):
                return YahooOAuth("id", "secret", "https://test.invalid/oauth/yahoo/callback",
                                  vault, post=fail, clock=lambda: 100)
            with self.assertRaises(OAuthError):
                access(flow(store))
            with self.assertRaisesRegex(OAuthError, "outcome unknown"):
                access(flow(TokenStore(State(root), "yahoo")))
            self.assertEqual(calls, [1])

    def test_yahoo_daily_uses_imap_headers_and_cross_folder_summary(self):
        from yahoo_oauth import Tokens

        class Imap:
            host = HOST

            def list(self):
                return "OK", [b'() "/" "INBOX"', b'() "/" "04 AI &ggd6C18PlYt2fA-"']

            def select(self, folder, readonly):
                self.folder = folder
                return "OK", [b"1"]

            def response(self, name):
                return name, [b"7"]

            def uid(self, command, *args):
                if command == "SEARCH":
                    return "OK", [b"1"]
                self_test.assertIn("BODY.PEEK", args[-1])
                return "OK", [(b"1 (UID 1 FLAGS ())",
                               b"Message-ID: <fake@example.invalid>\r\n"
                               b"From: notifications@github.com\r\n"
                               b"Subject: [owner/repo] PR run failed: fixture\r\n"), b")"]

            def logout(self):
                pass

        self_test = self
        with TemporaryDirectory() as root:
            state = State(root)
            store = TokenStore(state, "yahoo")
            store.save(Tokens("fixture-access", "fixture-refresh", 3600, frozenset({"mail-r"})))
            flow = YahooOAuth("id", "secret", "https://test.invalid/oauth/yahoo/callback",
                              store, clock=lambda: 0)
            result = yahoo_daily(state, flow, {"address": "fixture@yahoo.com"},
                                 opener=lambda *_: Imap())
            self.assertEqual(result["confirmed"], 0)
            self.assertEqual(result["candidates"], 1)
            self.assertEqual(result["followups_by_folder"], {"INBOX": 1, "04 AI 與程式開發": 1})

    def test_due_worker_isolates_one_account_failure(self):
        from gmail_api import GmailError

        with TemporaryDirectory() as root:
            state = State(root)
            flows = {"failing": "bad", "working": "good"}
            config = {"accounts": {account: {"provider": "gmail"} for account in flows}}
            when = datetime(2026, 11, 29, 8, 0, tzinfo=TAIPEI)

            def job(flow, options, now):
                if flow == "bad":
                    raise GmailError("synthetic transient failure")
                return {"candidates": 0}

            self.assertEqual(run_once(state, flows, config, now=when, gmail_job=job),
                             {"failing": "retry_pending", "working": "observed"})
            self.assertEqual(run_once(State(root), flows, config, now=when,
                                      gmail_job=lambda *args: {"candidates": 0}),
                             {"failing": "observed", "working": "already_observed"})

    def test_gmail_sweep_checks_old_inbox_and_retains_prior_checkpoint(self):
        from apple_mail_inventory import CATEGORIES
        from cloud_runtime import gmail_daily
        from yahoo_oauth import Tokens

        old_checkpoint = 1700000000
        queries = []
        class GmailFixture:
            def labels(self):
                return {CATEGORIES[1]: "bank"}
            def search(self, query):
                queries.append(query)
                if query.startswith("after:"):
                    return [{"id": "new"}]
                if query.startswith("in:inbox"):
                    return [{"id": "old"}]
                return [{"id": "archived"}]
            def metadata(self, identifier):
                flags = ["STARRED", "bank"] if identifier == "archived" else ["INBOX"]
                return {"labelIds": flags, "internalDate": "1795932000000",
                        "payload": {"headers": [
                            {"name": "From", "value": "bank@example.invalid"},
                            {"name": "Subject", "value": "Bank statement due 2026-12-15"},
                        ]}}
        with TemporaryDirectory() as root:
            state = State(root)
            store = TokenStore(state, "gmail")
            store.save(Tokens("fixture", "fixture", 3600, None))
            flow = YahooOAuth("id", "secret", "https://test.invalid/oauth/gmail/callback",
                              store, clock=lambda: 0)
            result = gmail_daily(flow, {"address": "fixture@example.invalid",
                                       "mail_checkpoint": old_checkpoint},
                                 datetime(2026, 11, 30, 8, tzinfo=TAIPEI), client=lambda *_: GmailFixture())
        self.assertTrue(queries[0].startswith(f"after:{old_checkpoint} "))
        self.assertNotIn("after:", queries[1])
        self.assertEqual((result["recent_three_days"], result["inbox_checked"], result["unclassified"]), (1, 1, 2))
        self.assertEqual(result["followups"][0]["deadline"], "2026-12-15")
        self.assertEqual(result["followups"][0]["folders"], [CATEGORIES[1]])
