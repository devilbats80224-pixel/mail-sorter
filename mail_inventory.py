"""Read-only Yahoo IMAP inventory. No mail content or credentials are persisted."""

import fcntl
import getpass
import hashlib
import imaplib
import json
import os
import re
import sqlite3
import ssl
import subprocess
import sys
import time
import warnings
from base64 import b64decode
from collections import Counter
from pathlib import Path

HOST = "imap.mail.yahoo.com"
BATCH = 150
FOLDER = re.compile(rb'^\(([^)]*)\) (?:"(?:\\.|[^"])*"|NIL) (.+)$')
FLAG_FETCH = re.compile(rb'^\d+ \(UID (\d+) FLAGS \(([^)]*)\)\)$|^\d+ \(FLAGS \(([^)]*)\) UID (\d+)\)$')
EXCLUDED_NAMES = {"trash", "bulk mail", "spam", "junk", "垃圾桶", "垃圾郵件"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS folder (
    name BLOB PRIMARY KEY, epoch INTEGER NOT NULL, boundary INTEGER NOT NULL,
    latest_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS message (
    folder BLOB NOT NULL, epoch INTEGER NOT NULL, uid INTEGER NOT NULL,
    flags TEXT, removed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(folder, epoch, uid)
);
"""


class InventoryError(Exception):
    """A safe diagnostic that can be displayed without echoing server data."""


def mailbox_name(value):
    decoded = []
    for part in re.split(rb'(&[^-]*-)', value):
        if part == b'&-':
            decoded.append('&')
        elif part.startswith(b'&') and part.endswith(b'-'):
            encoded = part[1:-1].replace(b',', b'/')
            decoded.append(b64decode(encoded + b'=' * (-len(encoded) % 4), validate=True).decode('utf-16-be'))
        else:
            decoded.append(part.decode('ascii'))
    return ''.join(decoded)


def mailboxes(connection):
    status, rows = connection.list()
    if status != "OK":
        raise InventoryError("LIST failed")
    seen = set()
    for row in rows:
        match = FOLDER.fullmatch(row or b"")
        if not match:
            raise InventoryError("Unsupported LIST response")
        flags, name = match.groups()
        if name.startswith(b'"') and name.endswith(b'"'):
            name = re.sub(rb'\\(["\\])', rb'\1', name[1:-1])
        elif any(c in name for c in (b' ', b'"', b'{', b'}')):
            raise InventoryError("Unsupported mailbox name encoding")
        if name in seen or not name or b'\x00' in name or b'\r' in name or b'\n' in name:
            raise InventoryError("Invalid or duplicate mailbox name")
        seen.add(name)
        display = mailbox_name(name)
        roles = {value.lower() for value in flags.split()}
        excluded = roles.intersection({b'\\noselect', b'\\nonexistent', b'\\trash', b'\\junk'})
        yield name, display, bool(excluded or display.casefold() in EXCLUDED_NAMES)


def number_response(connection, key):
    if isinstance(connection, imaplib.IMAP4):
        # imaplib.response() pops response codes. Keep the selected mailbox
        # epoch available for the post-fetch check until the next SELECT.
        response = connection.untagged_responses.get(key)
    else:
        _, response = connection.response(key)
    if not response or not (response[-1] or b"").isdigit():
        raise InventoryError("Mailbox is missing " + key)
    return int(response[-1])


def examine(connection, name):
    quoted = b'"' + name.replace(b'\\', b'\\\\').replace(b'"', b'\\"') + b'"'
    status, response = connection.select(quoted, readonly=True)
    if status != "OK" or not response or not (response[-1] or b"").isdigit():
        raise InventoryError("EXAMINE failed")
    return number_response(connection, "UIDVALIDITY"), number_response(connection, "UIDNEXT"), int(response[-1])


def current_uids(connection):
    status, response = connection.uid("SEARCH", None, "ALL")
    if status != "OK" or len(response) != 1 or response[0] is None:
        raise InventoryError("UID SEARCH failed")
    values = response[0].split()
    if any(not v.isdigit() or not 0 < int(v) < 2**32 for v in values):
        raise InventoryError("Invalid UID returned")
    uids = {int(v) for v in values}
    if len(values) != len(uids):
        raise InventoryError("Duplicate UID returned")
    return uids


def decode_flags(rows, expected):
    found = {}
    for response in rows:
        # A server may also send unsolicited flag notifications. Entries without a
        # UID never satisfy a requested UID.
        match = FLAG_FETCH.fullmatch(response or b"")
        if not match:
            continue
        a, b, c, d = match.groups()
        uid = int(a or d)
        if uid in expected:
            if uid in found:
                raise InventoryError("Repeated UID FETCH response")
            found[uid] = (b if b is not None else c).decode("ascii").split()
    return found


def fetch_batch(connection, ids):
    expected = set(ids)
    uid_set = ','.join(map(str, ids))
    for retry in range(3):
        status, rows = connection.uid("FETCH", uid_set, "(UID FLAGS)")
        if status == "OK":
            found = decode_flags(rows, expected)
            absent = expected - found.keys()
            if not absent or absent.isdisjoint(current_uids(connection)):
                return found, absent
        if retry < 2:
            time.sleep(2 ** retry)
    raise InventoryError("UID FETCH incomplete after retry; batch remains resumable")


def scan_folder(connection, db, name):
    epoch, next_uid, server_count = examine(connection, name)
    observed = current_uids(connection)
    if any(uid >= next_uid for uid in observed):
        raise InventoryError("Mailbox changed between EXAMINE and SEARCH; rerun")
    previous = db.execute("SELECT epoch, boundary FROM folder WHERE name=?", (name,)).fetchone()
    if previous and previous[0] != epoch:
        raise InventoryError("UIDVALIDITY changed; preserve old ledger and investigate")
    if previous and next_uid < previous[1]:
        raise InventoryError("UIDNEXT moved backwards; preserve ledger")
    with db:
        db.execute(
            "INSERT INTO folder VALUES (?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET "
            "boundary=excluded.boundary, latest_count=excluded.latest_count",
            (name, epoch, next_uid, server_count),
        )
        db.executemany("INSERT OR IGNORE INTO message(folder, epoch, uid) VALUES (?, ?, ?)",
                       ((name, epoch, uid) for uid in sorted(observed)))
    while True:
        pending = db.execute(
            "SELECT uid FROM message WHERE folder=? AND epoch=? AND flags IS NULL AND NOT removed ORDER BY uid LIMIT ?",
            (name, epoch, BATCH),
        ).fetchall()
        if not pending:
            break
        ids = [row[0] for row in pending]
        found, removed = fetch_batch(connection, ids)
        with db:
            db.executemany("UPDATE message SET flags=? WHERE folder=? AND epoch=? AND uid=?",
                           ((json.dumps(flags), name, epoch, uid) for uid, flags in found.items()))
            db.executemany("UPDATE message SET removed=1 WHERE folder=? AND epoch=? AND uid=?",
                           ((name, epoch, uid) for uid in removed))
    counts = Counter()
    for uid, flags, removed in db.execute("SELECT uid, flags, removed FROM message WHERE folder=? AND epoch=?",
                                          (name, epoch)):
        if uid not in observed or removed:
            continue
        values = {f.casefold() for f in json.loads(flags)}
        counts["listed"] += 1
        counts["seen_at_fetch"] += "\\seen" in values
        counts["flagged_at_fetch"] += "\\flagged" in values
        counts["important_keyword_at_fetch"] += bool(values & {"$important", "\\important"})
    return {"examined_messages": server_count, "current_uid_list": len(observed),
            "uidvalidity": epoch, "uidnext": next_uid, "listed": counts["listed"],
            "seen_at_fetch": counts["seen_at_fetch"], "flagged_at_fetch": counts["flagged_at_fetch"],
            "important_keyword_at_fetch": counts["important_keyword_at_fetch"],
            "snapshot_reconciled": counts["listed"] == len(observed) == server_count}


def main():
    if not sys.stdin.isatty():
        raise InventoryError("Use your Mac Terminal for hidden credential entry")
    runtime = Path(__file__).resolve().parent / ".runtime"
    if not runtime.is_dir() or runtime.is_symlink():
        raise InventoryError("Verified external project runtime is missing")
    os.umask(0o077)
    address = input("Yahoo account email: ").strip()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+", address):
        raise InventoryError("Enter the full Yahoo account email")
    account = hashlib.sha256(address.casefold().encode()).hexdigest()[:20]
    database = runtime / (account + ".sqlite3")
    preflight = Path.home() / ".codex/workflows/project-artifact-preflight"
    result = subprocess.run(
        [str(preflight), "--project", "自動分類信箱", "--destination", str(database),
         "--classification", "PROJECT_DATA", "--receipt", str(runtime / "preflight-database.json")],
        stdout=subprocess.DEVNULL, check=False,
    )
    if result.returncode:
        raise InventoryError("External project storage check failed")
    with (runtime / "inventory.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise InventoryError("Another inventory already has the lock") from None
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("Yahoo app password (hidden): ")
        imaplib.Debug = 0
        with imaplib.IMAP4_SSL(HOST, 993, ssl_context=ssl.create_default_context(), timeout=25) as conn:
            conn.login(address, password.replace(" ", ""))
            del password
            with sqlite3.connect(database) as db:
                db.executescript(SCHEMA)
                complete = True
                for name, display, excluded in mailboxes(conn):
                    if excluded:
                        print(json.dumps({"folder": display, "status": "excluded"}, ensure_ascii=False), flush=True)
                        continue
                    stats = scan_folder(conn, db, name)
                    complete &= stats["snapshot_reconciled"]
                    print(json.dumps({"folder": display, **stats}, ensure_ascii=False), flush=True)
                print(json.dumps({"inventory_finished": True, "all_counts_reconciled": complete}), flush=True)


if __name__ == "__main__":
    try:
        main()
    except (InventoryError, imaplib.IMAP4.error, OSError, ValueError, sqlite3.Error, getpass.GetPassWarning) as error:
        # IMAP errors can include unaudited server text. Keep diagnostics generic.
        print(str(error) if isinstance(error, InventoryError) else type(error).__name__, file=sys.stderr)
        sys.exit(1)
