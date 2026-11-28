"""Prepare and reconcile bounded Yahoo promotion moves through Apple Mail."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from time import monotonic
from zoneinfo import ZoneInfo

from apple_mail_inventory import CATEGORIES, InventoryError, request, state_directory
from yahoo_classification import indexed_identities, inventory_headers
from yahoo_reviewed_templates import reviewed_matches
from yahoo_rate import Rate, feedback, server_throughput
from yahoo_server_receipt import ReadLimit, verify_messages
from mail_inventory import InventoryError as ServerReadError

DESTINATION = CATEGORIES[9]
DOMAINS = ("rutenmail.com.tw", "info.foodpanda.com.tw", "citiesocial.com", "pinkoi.com")
PROTECTED_SUBJECT = re.compile(
    r"訂單|付款|退款|取消|驗證|安全|登入|帳號|客服|收據|發票|訂閱|會員|配送|出貨|退貨|退費"
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS yahoo_move_batches (
    id INTEGER PRIMARY KEY, account TEXT NOT NULL, members TEXT NOT NULL,
    status TEXT NOT NULL, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS yahoo_move_observations (
    id INTEGER PRIMARY KEY, batch_id INTEGER NOT NULL, result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS yahoo_move_rate (
    account TEXT PRIMARY KEY, size INTEGER NOT NULL,
    failures INTEGER NOT NULL, next_check TEXT
);
CREATE TABLE IF NOT EXISTS yahoo_move_server_keys (
    batch_id INTEGER NOT NULL, local_identity INTEGER NOT NULL, message_id TEXT NOT NULL,
    PRIMARY KEY (batch_id, local_identity)
);
"""


def eligible(headers, identities, destination_keys):
    key_counts = Counter(identities.values())
    groups = {domain: [] for domain in DOMAINS}
    for mail_id, _, _, read, flag, urgent, sender, subject in headers:
        address = (sender or "").casefold()
        domain = address.rsplit("@", 1)[-1]
        key = identities.get(mail_id)
        if (domain not in groups or not key or key_counts[key] != 1 or key in destination_keys
                or (read, flag, urgent) != (0, 0, 0) or not subject or PROTECTED_SUBJECT.search(subject)
                or reviewed_matches(domain, subject) != {10}):
            continue
        groups[domain].append((mail_id, key))
    return [item for group in groups.values() for item in sorted(group)]


def answer(members, source, destination):
    moved = remaining = 0
    stars_or_read_changed = 0
    for _, key in members:
        if key not in source and destination.get(key) == [(0, 0, 0)]:
            moved += 1
        elif key not in destination and source.get(key) == [(0, 0, 0)]:
            remaining += 1
        elif any(state != (0, 0, 0) for state in source.get(key, []) + destination.get(key, [])):
            stars_or_read_changed += 1
    return {
        "expected": len(members), "local_confirmed": moved, "local_source_only": remaining,
        "unknown": len(members) - moved - remaining, "read_or_protection_mismatch": stars_or_read_changed,
        "server_confirmed": None,
    }


def snapshot():
    account, source_total, source_ids = request("ids", "INBOX")
    other, destination_total, destination_ids = request("ids", DESTINATION)
    if account != other or source_total != len(source_ids) or destination_total != len(destination_ids):
        raise InventoryError("Yahoo account or membership changed")
    source = Path.home() / "Library/Mail/V10/MailData/Envelope Index"
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        source_headers = inventory_headers(db, account, "INBOX", source_ids)
        destination_headers = inventory_headers(db, account, DESTINATION, destination_ids)
        memberships = indexed_identities(db, source_ids + destination_ids)
    return account, source_headers, destination_headers, memberships


def by_identity(headers, keys):
    results = {}
    for mail_id, _, _, read, flag, urgent, _, _ in headers:
        key = keys.get(mail_id)
        if key:
            results.setdefault(key, []).append((read, flag, urgent))
    return results


def native_move(account, members, mode):
    predicate = " or ".join(f"id is {int(message_id)}" for message_id, _ in members)
    script = f"""
    on run argv
      set accountKey to item 1 of argv
      set expectedCount to (item 2 of argv) as integer
      with timeout of 90 seconds
        tell application id "com.apple.mail"
          set accountRef to account id accountKey
          if (server name of accountRef as text) does not end with ".yahoo.com" then error "Account changed."
          set sourceBox to mailbox "INBOX" of accountRef
          set destBox to mailbox "10 廣告與促銷" of accountRef
          set sourceIDs to id of (every message of sourceBox whose {predicate})
          if (count of sourceIDs) is not expectedCount then error "Source membership changed."
          set flags to flagged status of (every message of sourceBox whose {predicate})
          set colors to flag index of (every message of sourceBox whose {predicate})
          set reads to read status of (every message of sourceBox whose {predicate})
          set deletedFlags to deleted status of (every message of sourceBox whose {predicate})
          set junkFlags to junk mail status of (every message of sourceBox whose {predicate})
          repeat with valuesRef in {{flags, reads, deletedFlags, junkFlags}}
            set checkedValues to contents of valuesRef
            if (count of checkedValues) is not expectedCount or checkedValues contains true then error "Message protection changed."
            if checkedValues contains missing value then error "Message protection is unknown."
          end repeat
          if (count of colors) is not expectedCount then error "Flag state changed."
          repeat with colorRef in colors
            if (contents of colorRef) is not -1 then error "Message is flagged."
          end repeat
          if item 3 of argv is "apply" then move (every message of sourceBox whose {predicate}) to destBox
        end tell
      end timeout
    end run
    """
    result = subprocess.run(["/usr/bin/osascript", "-", account, str(len(members)), mode], input=script,
                            capture_output=True, text=True, timeout=95)
    if result.returncode == 0:
        return "accepted"
    for detail in ("Account changed.", "Source membership changed.", "Message protection changed.",
                   "Message protection is unknown.", "Flag state changed.", "Message is flagged."):
        if detail in result.stderr:
            return detail
    matches = re.findall(r"\((-?\d+)\)", result.stderr)
    return "Apple Mail error " + (matches[-1] if matches else "unknown")


def run(mode, limit, *, server_connection=None):
    started = monotonic()
    operation_started = datetime.now(timezone.utc)
    root = state_directory(True)
    os.umask(0o077)
    with (root / "apple-mail.lock").open("a") as lock, closing(sqlite3.connect(root / "apple-mail.sqlite3")) as db:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db.executescript(SCHEMA)
        account, source, destination, keys = snapshot()
        account_hash = hashlib.sha256(account.encode()).hexdigest()
        now = datetime.now(ZoneInfo("Asia/Taipei"))
        rate = load_rate(db, account_hash)
        outstanding = db.execute(
            "SELECT id, members, status FROM yahoo_move_batches WHERE account=? "
            "AND status IN ('prepared','local_confirmed','reverted') ORDER BY id",
            (account_hash,),
        ).fetchall()
        if mode == "verify":
            if server_connection is None:
                raise InventoryError("No approved independent Yahoo verifier is available")
            for batch, _, status in outstanding:
                if status in {"prepared", "local_confirmed"}:
                    return confirm_batch(db, batch, server_connection)
            return {"status": "no_verifiable_batch"}
        if mode == "reconcile":
            reconciled = []
            source_keys = by_identity(source, keys)
            destination_keys = by_identity(destination, keys)
            for batch, raw, previous_status in outstanding:
                members = json.loads(raw)
                result = answer(members, source_keys, destination_keys)
                status = previous_status
                if previous_status == "local_confirmed" and result["local_source_only"] == len(members):
                    status = "reverted"
                    rate = feedback(rate, now, len(members), 0)
                    with db:
                        save_rate(db, account_hash, rate)
                receipt = {**result, "batch": batch, "status": status}
                save_observation(db, batch, receipt)
                reconciled.append(receipt)
            return {"checks": reconciled, "elapsed_seconds": round(monotonic() - started, 3)}
        candidates = eligible(source, keys, by_identity(destination, keys))
        if mode == "plan" or len(candidates) < limit:
            return {"capacity": len(candidates), "requested": limit, "plan_size": min(limit, len(candidates)),
                    "adaptive_size": rate.size, "next_check": rate.next_check.isoformat() if rate.next_check else None,
                    "blocked_batches": len(outstanding), "elapsed_seconds": round(monotonic() - started, 3)}
        members = candidates[:limit]
        if mode == "preflight":
            status = native_move(account, members, mode)
            return {"status": status, "checked": len(members), "elapsed_seconds": round(monotonic() - started, 3)}
        if outstanding:
            raise InventoryError("Destination has batches awaiting independent Yahoo confirmation or reconciliation")
        if rate.next_check and now < rate.next_check:
            raise InventoryError("Yahoo batch cooldown is active")
        if limit > rate.size:
            raise InventoryError("Requested size exceeds the adaptive Yahoo write limit")
        if server_connection is None:
            raise InventoryError("No approved independent Yahoo verifier is available for unattended writes")
        bindings = message_id_bindings(account, members)
        try:
            server_before = verify_messages(server_connection, DESTINATION, list(bindings.values()))
        except (ServerReadError, OSError) as error:
            with db:
                save_rate(db, account_hash, feedback(rate, datetime.now(timezone.utc), len(bindings), 0,
                                                    limited=isinstance(error, ReadLimit)))
            raise InventoryError("Yahoo pre-move read failed; waiting before another verification") from error
        if server_before["source_only"] != set(bindings.values()):
            raise InventoryError("Yahoo could not confirm every protected source state before moving")
        return apply_reviewed(db, account, account_hash, now, members, bindings, started, operation_started)


def message_id_bindings(account, members):
    predicate = " or ".join(f"id is {int(message_id)}" for message_id, _ in members)
    script = f"""
    on run args
      set accountKey to item 1 of args
      set pairs to {{}}
      tell application id "com.apple.mail"
        set sourceBox to mailbox "INBOX" of account id accountKey
        repeat with candidate in (every message of sourceBox whose {predicate})
          copy ((id of candidate as text) & tab & (message id of candidate as text)) to end of pairs
        end repeat
      end tell
      set AppleScript's text item delimiters to linefeed
      return pairs as text
    end run
    """
    process = subprocess.run(["/usr/bin/osascript", "-", account], input=script, capture_output=True,
                             text=True, timeout=45)
    if process.returncode:
        raise InventoryError("Apple Mail could not bind the planned Message-IDs")
    by_id = dict(members)
    bindings = {}
    for row in process.stdout.splitlines():
        identifier, message_id = row.split("\t", 1)
        local_id = int(identifier)
        value = message_id.strip()
        if local_id not in by_id or by_id[local_id] in bindings or not value or value == "missing value":
            raise InventoryError("Incomplete Apple Mail Message-ID binding")
        bindings[by_id[local_id]] = value if value.startswith("<") else f"<{value}>"
    if set(bindings) != set(by_id.values()):
        raise InventoryError("Incomplete Apple Mail Message-ID binding")
    return bindings


def apply_reviewed(db, account, account_hash, now, members, bindings, started, operation_started):
    """Execute only after an approved verifier has bound the receipt keys."""
    if not members:
        raise InventoryError("Cannot apply an empty Yahoo batch")
    if time(7, 45) <= now.time() <= time(9):
        raise InventoryError("The legacy Yahoo daily writer may be active")
    with db:
        batch = db.execute("INSERT INTO yahoo_move_batches(account,members,status,created) VALUES (?, ?, ?, ?)",
                           (account_hash, json.dumps(members), "prepared", operation_started.isoformat())).lastrowid
        db.executemany("INSERT INTO yahoo_move_server_keys VALUES (?,?,?)",
                       ((batch, key, value) for key, value in bindings.items()))
    move_started = monotonic()
    try:
        native_result = native_move(account, members, "apply")
    except subprocess.TimeoutExpired:
        native_result = "timeout"
    move_seconds = round(monotonic() - move_started, 3)
    completed = datetime.now(timezone.utc)
    with db:
        rate = load_rate(db, account_hash)
        save_rate(db, account_hash, Rate(rate.size, rate.failures, completed + timedelta(seconds=30)))
    new_account, source, destination, keys = snapshot()
    if new_account != account:
        raise InventoryError("Yahoo account changed after applying the batch")
    evidence = answer(members, by_identity(source, keys), by_identity(destination, keys))
    outcome = "local_confirmed" if evidence["local_confirmed"] == len(members) else "prepared"
    receipt = {**evidence, "batch": batch, "status": outcome, "native_move_status": native_result,
               "native_seconds": move_seconds, "elapsed_seconds": round(monotonic() - started, 3)}
    save_observation(db, batch, receipt)
    return receipt


def load_rate(db, account):
    row = db.execute("SELECT size,failures,next_check FROM yahoo_move_rate WHERE account=?", (account,)).fetchone()
    if row:
        return Rate(row[0], row[1], datetime.fromisoformat(row[2]) if row[2] else None)
    reverted = db.execute(
        "SELECT count(*),max(created) FROM yahoo_move_batches WHERE account=? AND status='reverted'",
        (account,),
    ).fetchone()
    if reverted[0]:
        observed = datetime.fromisoformat(reverted[1])
        previous_failures = min(5, reverted[0] - 1)
        rate = Rate(size=max(1, 8 // (2 ** previous_failures)), failures=previous_failures)
        return feedback(rate, observed, rate.size, 0)
    return Rate()


def save_rate(db, account, rate):
    db.execute("""
        INSERT INTO yahoo_move_rate VALUES (?,?,?,?)
        ON CONFLICT(account) DO UPDATE SET size=excluded.size, failures=excluded.failures, next_check=excluded.next_check
    """, (account, rate.size, rate.failures, rate.next_check.isoformat() if rate.next_check else None))


def confirm_batch(db, batch, connection, clock=lambda: datetime.now(timezone.utc)):
    """Use an already authorized Yahoo IMAP session, never an Apple Mail view."""

    row = db.execute("SELECT account,members,status,created FROM yahoo_move_batches WHERE id=?", (batch,)).fetchone()
    if row is None or row[2] not in {"prepared", "local_confirmed"}:
        raise InventoryError("Only a prepared Yahoo batch can receive a server result")
    account, members, _, created = row
    planned = {key for _, key in json.loads(members)}
    identifiers = dict(db.execute(
        "SELECT local_identity,message_id FROM yahoo_move_server_keys WHERE batch_id=?", (batch,),
    ))
    if identifiers.keys() != planned:
        raise InventoryError("Batch has no complete independent Message-ID binding")
    rate = load_rate(db, account)
    check_started = clock()
    if check_started < max(datetime.fromisoformat(created) + timedelta(seconds=30),
                           rate.next_check or check_started):
        raise InventoryError("Yahoo verification is still in the settle or backoff window")
    try:
        evidence = verify_messages(connection, DESTINATION, list(identifiers.values()))
    except (ServerReadError, OSError) as error:
        checked_at = clock()
        receipt = {"batch": batch, "status": "prepared", "expected": len(planned), "server_confirmed": None,
                   "unknown": len(planned), "server_messages_per_minute": None,
                   "server_read_limited": isinstance(error, ReadLimit), "checked_at": checked_at.isoformat()}
        with db:
            save_rate(db, account, feedback(rate, checked_at, len(planned), 0,
                                            limited=isinstance(error, ReadLimit)))
            save_observation_row(db, batch, receipt)
        return receipt
    checked_at = clock()
    count = len(evidence["confirmed"])
    throughput = server_throughput(datetime.fromisoformat(created), checked_at, count)
    status = "server_confirmed" if count == len(planned) else "prepared"
    receipt = {"batch": batch, "status": status, "expected": len(planned), "server_confirmed": count,
               "server_source_only": len(evidence["source_only"]), "unknown": len(evidence["unknown"]),
               "server_messages_per_minute": throughput, "checked_at": checked_at.isoformat()}
    with db:
        save_observation_row(db, batch, receipt)
        save_rate(db, account, feedback(rate, checked_at, len(planned), count))
    return receipt


def save_observation(db, batch, receipt):
    with db:
        save_observation_row(db, batch, receipt)


def save_observation_row(db, batch, receipt):
    db.execute("UPDATE yahoo_move_batches SET status=? WHERE id=?", (receipt["status"], batch))
    db.execute("INSERT INTO yahoo_move_observations(batch_id,result) VALUES (?, ?)",
               (batch, json.dumps(receipt)))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("mode", choices=("plan", "preflight", "apply", "reconcile", "verify"))
    cli.add_argument("--size", type=int, choices=range(1, 501), metavar="1..500", default=8)
    args = cli.parse_args()
    try:
        print(json.dumps(run(args.mode, args.size), ensure_ascii=False))
    except (InventoryError, OSError, sqlite3.Error, subprocess.TimeoutExpired, TypeError, ValueError) as error:
        print(str(error) if isinstance(error, InventoryError) else "Yahoo batch needs state reconciliation.",
              file=sys.stderr)
        sys.exit(1)
