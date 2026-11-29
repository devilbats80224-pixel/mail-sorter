"""Owner-operated HTTPS authorization and persistent daily MailSorter worker."""

from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from hmac import compare_digest
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import ssl
import sys
from time import sleep, time
from urllib.parse import parse_qs, urlsplit

from apple_mail_inventory import CATEGORIES
from gmail_api import Gmail, GmailError, GoogleOAuth
from mail_inventory import InventoryError, examine, mailboxes, number_response
from yahoo_classification import classify
from yahoo_imap_move import guarded_move, imap_session, reconcile_move
from yahoo_move_journal import move_lease
from yahoo_oauth import OAuthError, SCOPES, Tokens, YahooOAuth, connect_imap
from yahoo_server_receipt import FETCH
from yahoo_daily import due_slot

SCHEMA = """
CREATE TABLE IF NOT EXISTS token (account TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS refresh_pending (account TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS oauth_state (
    digest TEXT PRIMARY KEY, account TEXT NOT NULL, owner TEXT NOT NULL, expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS run (account TEXT PRIMARY KEY, slot TEXT NOT NULL, summary TEXT NOT NULL);
"""


class State:
    """Restricted files, with encryption supplied by the mounted persistent volume."""

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.stat().st_mode & 0o077:
            raise ValueError("Runtime storage must be private")
        with self.database("state.sqlite") as db:
            db.executescript(SCHEMA)

    @contextmanager
    def database(self, name):
        with closing(sqlite3.connect(self.root / name, timeout=10)) as db:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db

    @contextmanager
    def lock(self, name):
        with (self.root / (name + ".lock")).open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise InventoryError("A MailSorter worker already holds this lock") from None
            yield

    def issue(self, account, state, owner, now):
        with self.database("state.sqlite") as db:
            db.execute("DELETE FROM oauth_state WHERE expires <= ?", (now,))
            db.execute("INSERT INTO oauth_state VALUES (?,?,?,?)",
                       (digest(state), account, digest(owner), now + 600))

    def consume(self, account, state, owner, now):
        with self.database("state.sqlite") as db:
            row = db.execute(
                "DELETE FROM oauth_state WHERE digest=? AND account=? AND owner=? AND expires>? RETURNING digest",
                (digest(state), account, digest(owner), now),
            ).fetchone()
        return state if row else None

    def due(self, account, slot):
        with self.database("state.sqlite") as db:
            row = db.execute("SELECT slot FROM run WHERE account=?", (account,)).fetchone()
        return row[0] if row and row[0] >= slot else None

    def finish(self, account, slot, summary):
        with self.database("state.sqlite") as db:
            db.execute("INSERT OR REPLACE INTO run VALUES(?,?,?)", (account, slot, json.dumps(summary)))


def digest(value):
    return sha256(value.encode()).hexdigest()


class TokenStore:
    def __init__(self, state, account):
        self.state = state
        self.account = account

    @contextmanager
    def transaction(self):
        with self.state.lock("token-" + self.account):
            yield self

    def load(self):
        with self.state.database("state.sqlite") as db:
            row = db.execute("SELECT value FROM token WHERE account=?", (self.account,)).fetchone()
        if not row:
            return None
        value = json.loads(row[0])
        value["scopes"] = frozenset(value["scopes"]) if value["scopes"] is not None else None
        return Tokens(**value)

    def save(self, tokens):
        value = asdict(tokens)
        value["scopes"] = sorted(tokens.scopes) if tokens.scopes is not None else None
        with self.state.database("state.sqlite") as db:
            db.execute("INSERT OR REPLACE INTO token VALUES(?,?)", (self.account, json.dumps(value)))
            db.execute("DELETE FROM refresh_pending WHERE account=?", (self.account,))

    def begin_refresh(self):
        with self.state.database("state.sqlite") as db:
            if db.execute("INSERT OR IGNORE INTO refresh_pending VALUES(?)", (self.account,)).rowcount != 1:
                raise OAuthError("Previous refresh outcome unknown. Owner authorization is required.")


def access(flow):
    with flow.store.transaction() as vault:
        tokens = vault.load()
        if tokens is None:
            raise OAuthError("Owner authorization is required")
        if tokens.expires_at <= flow.clock() + 60:
            # Mark before the request, since the provider can rotate the old
            # credential even when the response is lost. Consent clears it.
            vault.begin_refresh()
            tokens = flow._request({"grant_type": "refresh_token", "refresh_token": tokens.refresh}, tokens)
            vault.save(tokens)
    return tokens


def query_one(params, key):
    values = params.get(key, ())
    return values[0] if len(values) == 1 and 0 < len(values[0]) <= 2048 else None


def handler(state, flows, owner, *, clock=time):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Never log callback URLs, query values or authorization headers.

        def respond(self, code, message="", headers=()):
            self.send_response(code)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(message.encode())

        def do_GET(self):
            from secrets import token_urlsafe

            url = urlsplit(self.path)
            segments = url.path.strip("/").split("/")
            if len(segments) != 3 or segments[0] != "oauth" or segments[1] not in flows:
                return self.respond(404)
            _, account, operation = segments
            flow = flows[account]
            if operation == "start":
                supplied = self.headers.get("Authorization", "")
                if not supplied.isascii() or not compare_digest(supplied, owner):
                    return self.respond(401, headers=(("WWW-Authenticate", 'Basic realm="MailSorter"'),))
                session = token_urlsafe(32)
                nonce, redirect = flow.begin()
                state.issue(account, nonce, session, clock())
                return self.respond(303, headers=(
                    ("Set-Cookie", f"mailowner={session}; Path=/oauth/{account}/; Secure; HttpOnly; SameSite=Lax; Max-Age=600"),
                    ("Location", redirect),
                ))
            if operation != "callback" or len(url.query) > 8192:
                return self.respond(404)
            try:
                params = parse_qs(url.query, max_num_fields=12)
                nonce, code = query_one(params, "state"), query_one(params, "code")
                cookie = SimpleCookie(self.headers.get("Cookie", "")).get("mailowner")
                if not nonce or not code or not cookie or not nonce.isascii() or not cookie.value.isascii():
                    return self.respond(400, "Authorization could not be verified.")
                flow.exchange(code, nonce, lambda: state.consume(account, nonce, cookie.value, clock()))
            except (ValueError, OAuthError, GmailError, InventoryError, sqlite3.Error):
                return self.respond(400, "Authorization could not be completed.")
            return self.respond(200, "MailSorter authorization stored.",
                                (("Set-Cookie", f"mailowner=; Path=/oauth/{account}/; Secure; HttpOnly; Max-Age=0"),))

    return Handler


def yahoo_headers(connection, folder, criteria):
    epoch, _, _ = examine(connection, folder)
    status, data = connection.uid("SEARCH", None, criteria)
    if status != "OK" or len(data) != 1 or not isinstance(data[0], bytes):
        raise InventoryError("Yahoo search failed")
    ids = data[0].split()
    if len(set(ids)) != len(ids):
        raise InventoryError("Yahoo returned duplicate UIDs")
    for start in range(0, len(ids), 40):
        batch = ids[start:start + 40]
        if any(not uid.isdigit() or not 0 < int(uid) < 2**32 for uid in batch):
            raise InventoryError("Invalid Yahoo UID")
        query = b",".join(batch).decode()
        status, data = connection.uid("FETCH", query, "(UID FLAGS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT)])")
        if status != "OK":
            raise InventoryError("Yahoo header retrieval failed")
        parsed = {}
        for item in data:
            if not isinstance(item, tuple) or len(item) != 2:
                continue
            match = FETCH.search(item[0])
            uid = (match[1] or match[4]) if match else None
            if uid not in batch or uid in parsed:
                raise InventoryError("Yahoo header response UID did not match")
            parsed[uid] = BytesParser(policy=policy.default).parsebytes(item[1], headersonly=True)
        if parsed.keys() != set(batch):
            raise InventoryError("Yahoo header scan incomplete")
        yield from parsed.values()
    if number_response(connection, "UIDVALIDITY") != epoch:
        raise InventoryError("Yahoo folder epoch changed")


def yahoo_daily(state, flow, options, *, opener=connect_imap):
    def open_mail():
        return opener(options["address"], access(flow))

    journal_path = state.root / "yahoo-moves.sqlite"
    with move_lease(journal_path, reconcile=True) as journal:
        pending = journal.pending()
        if pending:
            journal.record_receipt(reconcile_move(open_mail, pending))
    with imap_session(open_mail) as connection:
        folders = {name: wire for wire, name, excluded in mailboxes(connection)
                   if not excluded and (name.casefold() == "inbox" or name in CATEGORIES)}
        inboxes = [wire for name, wire in folders.items() if name.casefold() == "inbox"]
        if len(inboxes) != 1:
            raise InventoryError("Yahoo INBOX missing")
        candidates = {}
        for msg in yahoo_headers(connection, inboxes[0], "ALL"):
            category = CATEGORIES[classify(str(msg.get("From", "")), str(msg.get("Subject", ""))) - 1]
            identifier = msg.get("Message-ID")
            if identifier and not category.startswith(("09 ", "10 ")):
                candidates.setdefault(category, []).append(str(identifier))
    confirmed = 0
    if options.get("enable_writes") is True:
        scopes = access(flow).scopes
        if not scopes and set(options.get("ydn_confirmed_scopes", ())) == SCOPES:
            scopes = SCOPES
        for category, ids in candidates.items():
            for start in range(0, len(ids), 20):
                result = guarded_move(open_mail, open_mail, category, ids[start:start + 20],
                                      scopes=scopes, lease=move_lease(journal_path),
                                      held_folders=CATEGORIES[8:10])
                confirmed += list(result.values()).count("confirmed")
                if any(status != "confirmed" for status in result.values()):
                    raise InventoryError("Yahoo receipt pending")
    with imap_session(open_mail) as connection:
        summary = {}
        for name, wire in folders.items():
            count = 0
            for msg in yahoo_headers(connection, wire, "OR UNSEEN FLAGGED"):
                subject = str(msg.get("Subject", ""))
                category = classify(str(msg.get("From", "")), subject)
                count += int(category in {1, 2, 3, 5} or (category == 4 and "failed" in subject.casefold()))
            summary[name] = count
    return {"confirmed": confirmed, "candidates": sum(map(len, candidates.values())), "followups_by_folder": summary}


def gmail_daily(flow, options, now, *, client=Gmail):
    gmail = client(options["address"], access(flow).access)
    labels = gmail.labels()
    known = {value for name, value in labels.items() if name in CATEGORIES}
    # Recheck the Inbox incrementally through a rolling window. Older backlog
    # remains in the existing historical workflow unless explicitly backfilled.
    since = int((now - timedelta(days=7)).timestamp())
    candidates = {}
    followups = 0
    for result in gmail.search(f"in:inbox after:{since} -in:spam -in:trash -in:drafts"):
        message = gmail.metadata(result["id"])
        flags = set(message["labelIds"])
        headers = {header["name"].casefold(): header["value"] for header in message["payload"]["headers"]}
        category = classify(headers.get("from"), headers.get("subject"))
        if not flags & known and category != 12 and CATEGORIES[category - 1] in labels:
            candidates.setdefault(labels[CATEGORIES[category - 1]], []).append(result["id"])
    for _ in gmail.search(f"after:{since} -in:spam -in:trash -in:drafts {{is:important is:starred}}"):
        followups += 1
    if options.get("enable_writes") is True:
        for label, ids in candidates.items():
            for start in range(0, len(ids), 100):
                gmail.label_batch(ids[start:start + 100], label)
    return {"candidates": sum(map(len, candidates.values())), "important_or_starred_recent": followups}


def run_once(state, flows, config, *, now, yahoo_job=yahoo_daily, gmail_job=gmail_daily):
    slot = due_slot(now)
    outcomes = {}
    with state.lock("daily"):
        for name, flow in flows.items():
            if state.due(name, slot):
                outcomes[name] = "already_observed"
                continue
            try:
                options = config["accounts"][name]
                summary = (yahoo_job(state, flow, options) if options["provider"] == "yahoo"
                           else gmail_job(flow, options, now))
                state.finish(name, slot, summary)
                outcomes[name] = "observed"
            except (OAuthError, GmailError, InventoryError, OSError, sqlite3.Error):
                outcomes[name] = "retry_pending"
    return outcomes


def main():
    os.umask(0o077)
    config = json.loads(Path(os.environ["MAILSORTER_CONFIG"]).read_text())
    state = State(os.environ["MAILSORTER_STATE"])
    flows = {}
    for name, options in config["accounts"].items():
        if not name.isascii() or not name.replace("-", "").isalnum():
            raise ValueError("Invalid account alias")
        callback = config["public_origin"].rstrip("/") + f"/oauth/{name}/callback"
        args = (options["client_id"], options["client_secret"], callback, TokenStore(state, name))
        if options["provider"] == "yahoo":
            flows[name] = YahooOAuth(*args)
        elif options["provider"] == "gmail":
            flows[name] = GoogleOAuth(options["address"], *args)
        else:
            raise ValueError("Unknown mail provider")
    if sys.argv[1:] == ["worker"]:
        while True:
            print(json.dumps(run_once(state, flows, config, now=datetime.now().astimezone())), flush=True)
            sleep(60)
    elif sys.argv[1:] == ["serve"]:
        owner = config["owner_basic_header"]
        if not owner.startswith("Basic ") or len(owner) < 38:
            raise ValueError("Expected a high-entropy owner access secret")
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(config["tls_certificate"], config["tls_key"])
        server = HTTPServer(("0.0.0.0", 8443), handler(state, flows, owner))
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        server.serve_forever()
    else:
        raise SystemExit("Expected worker or serve")


if __name__ == "__main__":
    main()
