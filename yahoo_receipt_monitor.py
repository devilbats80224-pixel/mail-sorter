"""Observe Yahoo move receipts independently of the daily classification slot."""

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

from apple_mail_inventory import CATEGORIES, InventoryError, check_folders, request, state_directory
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


def local_inventory(index, account, identities):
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
    if not folders:
        raise InventoryError("No safe local Yahoo folders were found")
    placeholders = ",".join("?" for _ in folders)
    for folder_id, count in index.execute(
        f"SELECT mailbox,count(*) FROM messages WHERE mailbox IN ({placeholders}) AND deleted=0 GROUP BY mailbox",
        tuple(folders),
    ):
        counts[folders[folder_id]] = count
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
    return counts, result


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


def run(server_connection=None):
    runtime = state_directory(True)
    os.umask(0o077)
    with (runtime / "apple-mail.lock").open("a") as lock, closing(sqlite3.connect(runtime / "apple-mail.sqlite3")) as state:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state.executescript(BATCH_SCHEMA + SCHEMA)
        account, folders = request("folders")
        key = hashlib.sha256(account.encode()).hexdigest()
        native = check_folders(folders)
        batches = active_batches(state, key)
        index_path = Path.home() / "Library/Mail/V10/MailData/Envelope Index"
        identities = {identity for _, _, _, rows, _ in batches for _, identity in rows}
        counts, locations, index_status = read_local_index(index_path, account, identities)
        now = datetime.now(timezone.utc)
        observation = {
            "checked": now.isoformat(),
            "local_identity_source": index_status,
            "folders": {name: {**native[name], "local_index_messages": counts.get(name)}
                        for name in ("INBOX", CATEGORIES[8], CATEGORIES[9]) if name in native},
            "receipts": summarize(batches, locations),
            "independent_server": verify_due(state, key, batches, now, server_connection),
        }
        with state:
            state.execute("""
                INSERT INTO yahoo_receipt_monitor VALUES (?,?,?)
                ON CONFLICT(account) DO UPDATE SET checked=excluded.checked,observation=excluded.observation
            """, (key, now.isoformat(), json.dumps(observation, ensure_ascii=False)))
    return observation


if __name__ == "__main__":
    try:
        print(json.dumps(run(), ensure_ascii=False))
    except (InventoryError, OSError, sqlite3.Error, TypeError, ValueError):
        print("Yahoo receipt observation could not complete; stored receipts remain unchanged.", file=sys.stderr)
        sys.exit(1)
