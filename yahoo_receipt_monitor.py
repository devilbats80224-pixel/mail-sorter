"""Observe Yahoo move receipts independently of the daily classification slot."""

import argparse
import re
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
from urllib.parse import unquote

from apple_mail_inventory import CATEGORIES, InventoryError, state_directory
from yahoo_batch import SCHEMA as BATCH_SCHEMA
from yahoo_batch import confirm_batch, load_rate

TRACKED = {"INBOX", *CATEGORIES}
SCHEMA = """
CREATE TABLE IF NOT EXISTS yahoo_receipt_monitor (
    account TEXT PRIMARY KEY, checked TEXT NOT NULL, observation TEXT NOT NULL
);
"""


def active_batches(db, account):
    result = [
        ("promotion", batch, status, json.loads(members), created)
        for batch, status, members, created in db.execute(
            """SELECT id,status,members,created FROM yahoo_move_batches WHERE account=?
               AND status IN ('prepared','local_confirmed','reverted') ORDER BY id""", (account,),
        )
    ]
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='yahoo_controlled_news'").fetchone():
        result.extend(
            ("newsletter", batch, status, json.loads(members), started)
            for batch, status, members, started in db.execute(
                """SELECT id,status,members,started FROM yahoo_controlled_news
                   WHERE status IN ('prepared','local_confirmed','pending_server',
                                    'server_confirmed_with_local_flag_discrepancy')"""
            )
        )
    return result


def local_inventory(index, account, identities, *, details=False):
    prefix = f"imap://{account}/"
    folders = {}
    for folder_id, url in index.execute("SELECT rowid,url FROM mailboxes"):
        if url and url[:len(prefix)].casefold() == prefix.casefold():
            name = unquote(url[len(prefix):])
            if name in TRACKED:
                if name in folders.values():
                    raise InventoryError("Duplicate Yahoo folder in local index")
                folders[folder_id] = name
    result = defaultdict(list)
    counts = dict.fromkeys(folders.values(), 0)
    unread = dict.fromkeys(folders.values(), 0)
    if not folders:
        raise InventoryError("No safe local Yahoo folders were found")
    placeholders = ",".join("?" for _ in folders)
    for folder_id, count, unread_count in index.execute(
        f"SELECT mailbox,count(*),sum(CASE WHEN read=0 THEN 1 ELSE 0 END) FROM messages WHERE mailbox IN ({placeholders}) AND deleted=0 GROUP BY mailbox",
        tuple(folders),
    ):
        counts[folders[folder_id]] = count
        unread[folders[folder_id]] = unread_count
    ordered = sorted(identities)
    for offset in range(0, len(ordered), 400):
        chunk = ordered[offset:offset + 400]
        key_slots = ",".join("?" for _ in chunk)
        for key, folder, read, flagged, urgent in index.execute(
            f"""SELECT global_message_id,mailbox,read,flagged,is_urgent FROM messages WHERE deleted=0
                AND mailbox IN ({placeholders}) AND global_message_id IN ({key_slots})""",
            (*folders, *chunk),
        ):
            result[key].append((folders[folder], read, flagged, urgent))
    return (counts, unread, result) if details else (counts, result)


def summarize(batches, locations):
    observations = []
    for kind, batch, status, members, _ in batches:
        counts = Counter()
        destination = CATEGORIES[8 if kind == "newsletter" else 9]
        for _, identity in members:
            if locations is None:
                counts["local_identity_unobserved"] += 1
                continue
            matches = locations.get(identity, ())
            if len(matches) != 1:
                counts["ambiguous" if matches else "outside_visible_scope"] += 1
                continue
            folder, read, flag, urgent = matches[0]
            counts["local_destination" if folder == destination else
                   "local_source" if folder == "INBOX" else "other_visible_folder"] += 1
            if (read, flag, urgent) != (0, 0, 0):
                counts["local_flag_differences"] += 1
        observations.append({"batch_type": kind, "batch": batch, "recorded_status": status,
                             "expected": len(members), **counts})
    return observations


def verify_due(db, account, batches, now, connection):
    if connection is None:
        return {"status": "independent_connection_unavailable"}
    rate = load_rate(db, account)
    selected = next(((batch, created) for kind, batch, status, _, created in batches
                     if kind == "promotion" and status in {"prepared", "local_confirmed"}), None)
    if selected is None:
        return {"status": "no_eligible_server_receipt"}
    batch, created = selected
    if now < max(datetime.fromisoformat(created) + timedelta(seconds=30), rate.next_check or now):
        return {"status": "waiting_for_retry_window"}
    try:
        return confirm_batch(db, batch, connection)
    except InventoryError:
        return {"status": "server_receipt_not_ready"}


def read_local_index(index_path, account, identities):
    try:
        index = sqlite3.connect(index_path.as_uri() + "?mode=ro", uri=True, timeout=2)
    except sqlite3.OperationalError as error:
        if getattr(error, "sqlite_errorcode", 0) & 255 != sqlite3.SQLITE_CANTOPEN:
            raise
        return {}, None, "index_cannot_open"
    with closing(index):
        index.execute("PRAGMA query_only=ON")
        index.execute("BEGIN")
        counts, locations = local_inventory(index, account, identities)
    return counts, locations, "index_available"


def run(server_connection=None, *, account_pin, index_path=None):
    """Read only an explicitly pinned account from Mail's cached SQLite index.

    The background path never sends AppleEvents, including when the index is
    unavailable. An unavailable index is not proof that a message moved.
    """
    if not re.fullmatch(r"[0-9a-f]{64}", account_pin):
        raise InventoryError("Invalid pinned account")
    if index_path is None:
        index_path = Path.home() / "Library/Mail/V10/MailData/Envelope Index"
    runtime = state_directory(True)
    os.umask(0o077)
    with (runtime / "apple-mail.lock").open("a") as lock, closing(sqlite3.connect(runtime / "apple-mail.sqlite3")) as state:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state.executescript(BATCH_SCHEMA + SCHEMA)
        batches = active_batches(state, account_pin)
        identities = {identity for _, _, _, rows, _ in batches for _, identity in rows}
        try:
            index = sqlite3.connect(index_path.as_uri() + "?mode=ro", uri=True, timeout=2)
        except sqlite3.OperationalError as error:
            raise InventoryError("Local index unavailable; prior receipt was preserved") from error
        with closing(index):
            index.execute("PRAGMA query_only=ON")
            index.execute("BEGIN")
            accounts = {
                url[7:].split("/", 1)[0]
                for (url,) in index.execute("SELECT DISTINCT url FROM mailboxes")
                if isinstance(url, str) and url.startswith("imap://")
            }
            matched = {account for account in accounts if hashlib.sha256(account.encode()).hexdigest() == account_pin}
            if len(matched) != 1:
                raise InventoryError("No matching pinned account in local index")
            counts, unread, locations = local_inventory(index, matched.pop(), identities, details=True)
        now = datetime.now(timezone.utc)
        observation = {
            "checked": now.isoformat(),
            "local_identity_source": "cached_index_only",
            "folders": {name: {"local_index_messages": counts[name], "local_index_unread": unread[name]}
                        for name in ("INBOX", CATEGORIES[8], CATEGORIES[9]) if name in counts},
            "receipts": summarize(batches, locations),
            "independent_server": verify_due(state, account_pin, batches, now, server_connection),
        }
        with state:
            state.execute("""
                INSERT INTO yahoo_receipt_monitor VALUES (?,?,?)
                ON CONFLICT(account) DO UPDATE SET checked=excluded.checked,observation=excluded.observation
            """, (account_pin, now.isoformat(), json.dumps(observation, ensure_ascii=False)))
    return observation


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Observe a pinned Yahoo account without opening Apple Mail")
    parser.add_argument("--account-pin-file", required=True, type=Path,
                        help="Private local file holding the existing Yahoo account identifier's SHA-256")
    options = parser.parse_args()
    try:
        if options.account_pin_file.is_symlink() or options.account_pin_file.stat().st_mode & 0o077:
            raise InventoryError("Expected owner-only account pin file")
        print(json.dumps(run(account_pin=options.account_pin_file.read_text().strip()), ensure_ascii=False))
    except (InventoryError, OSError, sqlite3.Error, TypeError, ValueError):
        print("Yahoo receipt observation could not complete; stored receipts remain unchanged.", file=sys.stderr)
        sys.exit(1)
