"""Route inbox messages through Apple Mail with independently checked receipts."""
import argparse
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import sqlite3
import subprocess
import sys

from apple_mail_inventory import CATEGORIES, InventoryError, request, state_directory
from yahoo_classification import classify, indexed_identities, inventory_headers, read_headers

HOLDS = {9, 10}
SCHEMA = """
CREATE TABLE IF NOT EXISTS yahoo_folder_routes (
    id INTEGER PRIMARY KEY, account TEXT NOT NULL, category INTEGER NOT NULL,
    status TEXT NOT NULL, members TEXT NOT NULL, created TEXT NOT NULL
);
"""


def fingerprint(subject):
    data = (subject or "").strip().encode("utf-16-le")
    value = 2166136261
    for pos in range(0, len(data), 2):
        value = ((value ^ int.from_bytes(data[pos:pos + 2], "little")) * 16777619) & 0xffffffff
    return f"{value:08x}"


def plan_rows(rows, identities):
    counts = Counter(identities.values())
    subjects = Counter(fingerprint(row[7]) for row in rows)
    planned = []
    for local, _, _, read, star, important, sender, subject in rows:
        identity = identities.get(local)
        digest = fingerprint(subject)
        if not identity or counts[identity] != 1 or subjects[digest] != 1:
            continue
        if any(type(flag) is not int or flag not in (0, 1) for flag in (read, star, important)):
            continue
        planned.append((local, identity, classify(sender, subject), digest, 1 - read, star, important))
    return planned


def inventory(category=None):
    account, count, ids = request("ids", "INBOX")
    if count != len(ids) or len(ids) != len(set(ids)):
        raise InventoryError("Incomplete Apple Mail Inbox membership")
    path = Path.home() / "Library/Mail/V10/MailData/Envelope Index"
    if category is not None:
        other, target_count, target_ids = request("ids", CATEGORIES[category - 1])
        if other != account or target_count != len(target_ids):
            raise InventoryError("Incomplete Apple Mail destination membership")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        source = inventory_headers(db, account, "INBOX", ids)
        target = inventory_headers(db, account, CATEGORIES[category - 1], target_ids) if category is not None else []
        identities = indexed_identities(db, ids + [row[0] for row in target])
    return account, source, target, identities


def observed(rows):
    return Counter((fingerprint(row[7]), 1 - row[3], row[4]) for row in rows)


def check_before(source, target, planned, proof):
    if observed(source) != Counter(map(tuple, proof["source"])) or observed(target) != Counter(map(tuple, proof["destination"])):
        raise InventoryError("Yahoo web and Apple Mail folder snapshots do not agree")
    target_subjects = {item[0] for item in observed(target)}
    return [row for row in planned if row[3] not in target_subjects]


def server_confirmed(members, proof):
    source = Counter(row[0] for row in proof["source"])
    destination = Counter(map(tuple, proof["destination"]))
    digests = Counter(row[0] for row in proof["destination"])
    return all(source[row[3]] == 0 and digests[row[3]] == 1
               and destination[tuple(row[3:6])] == 1 for row in members)


def native_route(account, category, members, *, apply):
    if category not in range(1, 13) or category in HOLDS:
        raise InventoryError("Destination is held or unknown")
    predicate = " or ".join(f"id is {int(row[0])}" for row in members)
    # Per-message lookup preserves the association between each ID and its expected flags.
    script = """
on run args
    set accountKey to item 1 of args
    set boxName to item 2 of args
    set shouldMove to item 3 of args is "apply"
    tell application id "com.apple.mail"
        set accountRef to account id accountKey
        if (server name of accountRef as text) does not end with ".yahoo.com" then error "Account changed"
        set sourceBox to mailbox "INBOX" of accountRef
        set destBox to mailbox boxName of accountRef
        repeat with argIndex from 4 to (count args) by 3
            set messageID to (item argIndex of args) as integer
            set expectedUnread to (item (argIndex + 1) of args) is "1"
            set expectedStar to (item (argIndex + 2) of args) is "1"
            set foundMessages to every message of sourceBox whose id is messageID
            if (count foundMessages) is not 1 then error "Source changed"
            set candidate to item 1 of foundMessages
            if (read status of candidate) is not (not expectedUnread) then error "Read state changed"
            if (flagged status of candidate) is not expectedStar then error "Flag state changed"
            if (deleted status of candidate) is not false or (junk mail status of candidate) is not false then error "Deleted or junk state"
            set flagColor to flag index of candidate
            if flagColor is missing value then error "Flag index unknown"
        end repeat
        if shouldMove then move (every message of sourceBox whose __PREDICATE__) to destBox
    end tell
end run
"""
    script = script.replace("__PREDICATE__", predicate)
    args = [str(value) for row in members for value in (row[0], row[4], row[5])]
    result = subprocess.run(["/usr/bin/osascript", "-", account, CATEGORIES[category - 1],
                             "apply" if apply else "check", *args],
                            input=script, capture_output=True, text=True, timeout=95)
    if result.returncode:
        raise InventoryError("Apple Mail did not accept the checked route: " +
                             next((s for s in ("Account changed", "Source changed", "Read state changed",
                                              "Flag state changed", "Deleted or junk state", "Flag index unknown")
                                   if s in result.stderr), "AppleScript error"))


@contextmanager
def state():
    root = state_directory(True)
    os.umask(0o077)
    with (root / "apple-mail.lock").open("a") as lock, closing(sqlite3.connect(root / "apple-mail.sqlite3")) as db:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db.executescript(SCHEMA)
        yield db


def route(category, limit, proof, *, apply):
    if category in HOLDS:
        raise InventoryError("Destination is held pending Yahoo synchronization recovery")
    with state() as db:
        account, source, target, keys = inventory(category)
        key = hashlib.sha256(account.encode()).hexdigest()
        if db.execute("SELECT 1 FROM yahoo_folder_routes WHERE account=? AND status='prepared'", (key,)).fetchone():
            raise InventoryError("A previously prepared route still needs Yahoo confirmation")
        previous = set()
        for raw, in db.execute("SELECT members FROM yahoo_folder_routes WHERE account=?", (key,)):
            previous.update(row[1] for row in json.loads(raw))
        for table in ("yahoo_move_batches", "yahoo_controlled_news"):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                for raw, in db.execute(f"SELECT members FROM {table}"):
                    previous.update(row[1] for row in json.loads(raw))
        planned = [row for row in plan_rows(source, keys) if row[2] == category and row[1] not in previous]
        members = check_before(source, target, planned, proof)[:limit]
        if not members:
            return {"status": "no_safe_batch", "planned": 0}
        native_route(account, category, members, apply=False)
        if not apply:
            return {"status": "preflight", "members": [row[3:6] for row in members]}
        with db:
            batch = db.execute("INSERT INTO yahoo_folder_routes(account,category,status,members,created) VALUES(?,?,?,?,?)",
                               (key, category, "prepared", json.dumps(members), datetime.now(timezone.utc).isoformat())).lastrowid
        native_route(account, category, members, apply=True)
        return {"status": "prepared", "batch": batch, "members": [row[3:6] for row in members]}


def confirm(batch, proof):
    with state() as db:
        stored = db.execute("SELECT account,category,status,members,created FROM yahoo_folder_routes WHERE id=?", (batch,)).fetchone()
        if stored is None or stored[2] != "prepared":
            raise InventoryError("No prepared route to confirm")
        key, category, _, raw, created = stored
        account, source, target, identities = inventory(category)
        members = json.loads(raw)
        if hashlib.sha256(account.encode()).hexdigest() != key:
            raise InventoryError("Yahoo account changed")
        check_before(source, target, [], proof)
        source_keys = Counter(identities.get(row[0]) for row in source)
        target_keys = Counter(identities.get(row[0]) for row in target)
        local_flags = {identities.get(row[0]): row[3:6] for row in target}
        moved = all(source_keys[row[1]] == 0 and target_keys[row[1]] == 1
                    and local_flags[row[1]] == (1 - row[4], row[5], row[6]) for row in members)
        confirmed = moved and server_confirmed(members, proof)
        still_at_source = observed(source)
        reverted = (datetime.now(timezone.utc) >= datetime.fromisoformat(created) + timedelta(minutes=15)
                    and all(source_keys[row[1]] == 1 and target_keys[row[1]] == 0
                            and still_at_source[tuple(row[3:6])] == 1 for row in members))
        status = "server_confirmed" if confirmed else "server_reverted" if reverted else "prepared"
        if status != "prepared":
            with db:
                db.execute("UPDATE yahoo_folder_routes SET status=? WHERE id=?", (status, batch))
        return {"status": status, "batch": batch, "confirmed": len(members) if confirmed else 0}


def plan():
    _, source, _, keys = inventory()
    rows = plan_rows(source, keys)
    return {"inbox": len(source), "unbound": len(source) - len(rows),
            "categories": dict(Counter(row[2] for row in rows)), "verified_moves": 0}


def summary():
    """Inspect flags and action cues in all Yahoo category folders without opening messages."""
    account, folders = request("folders")
    expected = {name: count for name, count, _ in folders
                if name in {"INBOX", *CATEGORIES}}
    if expected.keys() != {"INBOX", *CATEGORIES}:
        raise InventoryError("Yahoo summary cannot account for all category folders")
    path = Path.home() / "Library/Mail/V10/MailData/Envelope Index"
    results = {}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        for folder, expected_count in expected.items():
            rows, total = read_headers(db, account, folder)
            if total != expected_count or len(rows) != total:
                raise InventoryError("Yahoo summary folder membership has not reconciled")
            cues = Counter()
            for _, _, _, read, star, important, sender, subject in rows:
                if star or important:
                    cues["flagged_or_important"] += 1
                if not read and subject:
                    if (sender or "").casefold().endswith("@github.com") and re.search(
                            r"\b(?:run|checks?) failed\b", subject, re.I):
                        cues["unread_github_failures"] += 1
                    if re.search(r"請回覆|回覆期限|面試邀請|到期|\baction required\b|"
                                 r"\bRSVP\b|\binterview invitation\b|\bdue date\b", subject, re.I):
                        cues["unread_action_subjects"] += 1
            results[folder] = {"messages": total, **cues}
    return {"folders": results, "scope": "subject_and_local_flags"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "summary", "preflight", "apply", "confirm"))
    parser.add_argument("--category", type=int, choices=range(1, 13))
    parser.add_argument("--limit", type=int, choices=range(1, 9), default=1)
    parser.add_argument("--batch", type=int)
    options = parser.parse_args()
    if options.action == "plan":
        return plan()
    if options.action == "summary":
        return summary()
    if options.action == "confirm":
        if not options.batch:
            parser.error("confirm requires --batch")
        return confirm(options.batch, json.load(sys.stdin))
    if not options.category:
        parser.error("route requires --category")
    return route(options.category, options.limit, json.load(sys.stdin), apply=options.action == "apply")


if __name__ == "__main__":
    try:
        print(json.dumps(main()))
    except (InventoryError, OSError, sqlite3.Error, TypeError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        print(str(error) if isinstance(error, InventoryError) else "Yahoo route requires reconciliation.", file=sys.stderr)
        sys.exit(1)

