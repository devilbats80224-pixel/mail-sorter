from contextlib import contextmanager
import json
import unittest
from urllib.parse import parse_qs, urlsplit

from yahoo_oauth import OAuthError, SCOPES, Tokens, YahooOAuth, connect_imap


class Store:
    tokens = None

    @contextmanager
    def transaction(self):
        yield self

    def load(self):
        return self.tokens

    def save(self, value):
        self.tokens = value


class OAuthTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.calls = []
        self.result = {"token_type": "bearer", "expires_in": 3600, "access_token": "test-access",
                       "refresh_token": "test-rotation", "scope": "mail-r mail-w"}

        def post(request):
            self.calls.append(parse_qs(request.data.decode()))
            return json.dumps(self.result).encode()

        self.oauth = YahooOAuth("test-client", "test-secret", "https://test.invalid/callback", self.store,
                                post=post, clock=lambda: 300)

    def test_code_exchange_consumes_state_and_rejects_replay(self):
        state, url = self.oauth.begin()
        self.assertEqual(parse_qs(urlsplit(url).query)["state"], [state])
        pending = [state]
        consume = lambda: pending.pop() if pending else None
        tokens = self.oauth.exchange("test-code", state, consume)
        self.assertEqual(tokens.scopes, SCOPES)
        self.assertEqual(self.calls[0]["grant_type"], ["authorization_code"])
        with self.assertRaises(OAuthError):
            self.oauth.exchange("test-code", state, consume)
        self.assertEqual(len(self.calls), 1)

    def test_refresh_commits_rotation_and_uses_cached_access(self):
        self.store.tokens = Tokens("old-access", "old-refresh", 310, SCOPES)
        tokens = self.oauth.access()
        self.assertEqual(self.calls[0]["refresh_token"], ["old-refresh"])
        self.assertEqual(tokens.refresh, "test-rotation")
        self.assertEqual(self.oauth.access(), tokens)
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("test-access", repr(tokens))

    def test_refresh_retains_previous_token_and_tracks_scope_reduction(self):
        self.store.tokens = Tokens("old-access", "old-refresh", 100, SCOPES)
        self.result.pop("refresh_token")
        self.result["scope"] = "mail-r"
        tokens = self.oauth.access()
        self.assertEqual(tokens.scopes, {"mail-r"})
        self.assertEqual(tokens.refresh, "old-refresh")

    def test_malformed_refresh_does_not_replace_store_or_leak_response(self):
        old = self.store.tokens = Tokens("old-access", "old-refresh", 100, SCOPES)
        self.result["expires_in"] = "private-response"
        with self.assertRaisesRegex(OAuthError, "^Yahoo token response is invalid$"):
            self.oauth.access()
        self.assertEqual(self.store.tokens, old)

    def test_imap_uses_tls_and_oauthbearer(self):
        class Wire:
            capabilities = ("AUTH=OAUTHBEARER",)

            def authenticate(self, mechanism, respond):
                self.result = mechanism, respond(b""), respond(b"error")
                return "OK", []

        wire = Wire()
        def open_connection(host, port, ssl_context, timeout):
            self.assertEqual((host, port), ("imap.mail.yahoo.com", 993))
            self.assertTrue(ssl_context.check_hostname)
            return wire

        tokens = Tokens("fixture", "refresh", 400, SCOPES)
        self.assertIs(connect_imap("fixture@yahoo.com", tokens, connect=open_connection), wire)
        self.assertEqual(wire.result, ("OAUTHBEARER",
            b"n,a=fixture@yahoo.com,\x01host=imap.mail.yahoo.com\x01port=993\x01auth=Bearer fixture\x01\x01", b"\x01"))
