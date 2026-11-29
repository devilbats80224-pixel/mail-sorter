"""Yahoo authorization code and refresh flow. The caller supplies a locked secret store."""

from base64 import b64encode
from dataclasses import dataclass, field
from hmac import compare_digest
import imaplib
import json
from secrets import token_urlsafe
import ssl
from time import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from mail_inventory import HOST, InventoryError

AUTH = "https://api.login.yahoo.com/oauth2/request_auth"
TOKEN = "https://api.login.yahoo.com/oauth2/get_token"
SCOPES = frozenset({"mail-r", "mail-w"})


class OAuthError(Exception):
    """Safe diagnostic that contains no request or response values."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def post_token(request):
    with build_opener(NoRedirect()).open(request, timeout=20) as response:
        return response.read(65537)


@dataclass(frozen=True)
class Tokens:
    access: str = field(repr=False)
    refresh: str = field(repr=False)
    expires_at: float
    scopes: frozenset[str] | None


class YahooOAuth:
    token_endpoint = TOKEN

    def __init__(self, client_id, client_secret, callback, store, *, post=post_token, clock=time):
        parsed = urlsplit(callback)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.fragment or parsed.query):
            raise ValueError("Expected the registered HTTPS callback")
        self.client_id = client_id
        self._secret = client_secret
        self.callback = callback
        self.store = store
        self.post = post
        self.clock = clock

    def begin(self):
        state = token_urlsafe(32)
        return state, AUTH + "?" + urlencode({
            "client_id": self.client_id, "redirect_uri": self.callback,
            "response_type": "code", "scope": "mail-r mail-w", "state": state,
        })

    def exchange(self, code, state, consume_state):
        # consume_state atomically removes the pending state for this owner session.
        expected = consume_state()
        if (not isinstance(state, str) or not state.isascii() or not expected
                or not compare_digest(state, expected) or not code):
            raise OAuthError("Yahoo callback did not match a pending authorization")
        with self.store.transaction() as vault:
            tokens = self._request({"grant_type": "authorization_code", "code": code})
            vault.save(tokens)
        return tokens

    def access(self):
        # The transaction must serialize across workers and commit before use.
        with self.store.transaction() as vault:
            tokens = vault.load()
            if tokens is None:
                raise OAuthError("Yahoo authorization is required")
            if tokens.expires_at <= self.clock() + 60:
                tokens = self._request({
                    "grant_type": "refresh_token", "refresh_token": tokens.refresh,
                }, tokens)
                vault.save(tokens)
        return tokens

    def _request(self, form, previous=None):
        basic = b64encode(f"{self.client_id}:{self._secret}".encode()).decode("ascii")
        request = Request(self.token_endpoint, urlencode({"redirect_uri": self.callback, **form}).encode(), {
            "Authorization": "Basic " + basic,
            "Content-Type": "application/x-www-form-urlencoded",
        })
        try:
            raw = self.post(request)
        except HTTPError as error:
            status = error.code
            error.close()
            raise OAuthError(f"Yahoo token exchange returned HTTP {status}") from None
        except (URLError, OSError):
            raise OAuthError("Yahoo token exchange transport failed") from None
        try:
            if len(raw) > 65536:
                raise ValueError
            result = json.loads(raw)
            lifetime = result["expires_in"]
            access = result["access_token"]
            refresh = result.get("refresh_token", previous.refresh if previous else None)
            scope = result.get("scope")
            scopes = frozenset(scope.split()) if scope is not None else previous.scopes if previous else None
            if (result["token_type"].lower() != "bearer" or type(lifetime) is not int or lifetime <= 0
                    or not valid_sasl_field(access) or not valid_sasl_field(refresh)):
                raise ValueError
            return Tokens(access, refresh, self.clock() + lifetime, scopes)
        except (ValueError, AttributeError, KeyError, TypeError):
            raise OAuthError("Yahoo token response is invalid") from None


def valid_sasl_field(value):
    return isinstance(value, str) and bool(value) and all(32 < ord(char) < 127 for char in value)


def connect_imap(account, tokens, *, connect=imaplib.IMAP4_SSL):
    if not valid_sasl_field(account) or not valid_sasl_field(tokens.access) or "," in account or "=" in account:
        raise InventoryError("Invalid Yahoo IMAP identity or credential format")
    if tokens.scopes is not None and "mail-r" not in tokens.scopes:
        raise InventoryError("Yahoo did not grant mail-r")
    connection = None
    try:
        connection = connect(HOST, 993, ssl_context=ssl.create_default_context(), timeout=20)
        if "AUTH=OAUTHBEARER" not in connection.capabilities:
            raise InventoryError("Yahoo IMAP did not advertise OAUTHBEARER")
        initial = f"n,a={account},\x01host={HOST}\x01port=993\x01auth=Bearer {tokens.access}\x01\x01"
        responses = iter((initial.encode("ascii"), b"\x01"))
        status, _ = connection.authenticate("OAUTHBEARER", lambda _: next(responses, None))
        if status != "OK":
            raise InventoryError("Yahoo IMAP authorization failed")
        return connection
    except (InventoryError, imaplib.IMAP4.error, OSError):
        if connection is not None:
            try:
                connection.shutdown()
            except OSError:
                pass
        raise InventoryError("Yahoo IMAP OAuth session could not be established") from None
