"""Read local Yahoo mailbox metadata through Apple Mail's AppleScript interface."""

import argparse
from collections import Counter
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from email.utils import parseaddr
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCRIPT = ROOT / "apple_mail.applescript"
CATEGORIES = (
    "01 求職與面試", "02 銀行與帳務", "03 投資與交易", "04 AI 與程式開發",
    "05 帳號與安全", "06 購物與物流", "07 發票與收據", "08 訂閱與會員",
    "09 電子報與資訊", "10 廣告與促銷", "11 個人與其他", "12 待確認分類",
)
SYSTEM = {"INBOX", "Archive", "Sent", "Draft", "Drafts"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS inventory (
    account TEXT NOT NULL, folder TEXT NOT NULL, mail_id INTEGER NOT NULL,
    first_snapshot INTEGER NOT NULL, last_snapshot INTEGER NOT NULL,
    PRIMARY KEY (account, folder, mail_id)
);
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY, account TEXT NOT NULL, folder TEXT NOT NULL,
    membership TEXT NOT NULL, count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS preview_batches (
    account TEXT NOT NULL, folder TEXT NOT NULL, ordered_membership TEXT NOT NULL,
    start_offset INTEGER NOT NULL, end_offset INTEGER NOT NULL, stats TEXT NOT NULL,
    PRIMARY KEY (account, folder, ordered_membership, start_offset)
);
CREATE TABLE IF NOT EXISTS preview_messages (
    account TEXT NOT NULL, folder TEXT NOT NULL, mail_id INTEGER NOT NULL,
    unread INTEGER NOT NULL, outcome TEXT NOT NULL,
    PRIMARY KEY (account, folder, mail_id)
);
"""


class InventoryError(Exception):
    """An error without mailbox data or credentials."""


def request(*arguments):
    for attempt in range(3):
        try:
            result = subprocess.run(
                ["/usr/bin/osascript", str(SCRIPT), *arguments],
                capture_output=True, text=True, timeout=50, check=False,
            )
        except subprocess.TimeoutExpired:
            result = None
        if result is not None and result.returncode == 0:
            return json.loads(result.stdout)
        if result is not None:
            if "(-1743)" in result.stderr:
                raise InventoryError("macOS Automation permission for Mail is required")
            if "(-10004)" in result.stderr:
                raise InventoryError("The execution context rejected Mail AppleEvents (-10004)")
            if "(-1712)" not in result.stderr:
                raise InventoryError("Apple Mail rejected the read-only query")
        if attempt < 2:
            time.sleep(2**attempt)
    raise InventoryError("Apple Mail query timed out; no checkpoint was advanced")


def check_folders(rows):
    result = {}
    for name, count, unread in rows:
        if name not in SYSTEM and name not in CATEGORIES:
            continue
        if name in result or type(count) is not int or type(unread) is not int or not 0 <= unread <= count:
            raise InventoryError("Unreconciled mailbox counts")
        result[name] = {"local_messages": count, "local_unread": unread}
    return result


def store_snapshot(db, expected_account, folder, fetched, expected_count):
    account, count, raw_ids = fetched
    if account != expected_account:
        raise InventoryError("Mail account changed during scan")
    if type(count) is not int or count != expected_count or len(raw_ids) != count:
        raise InventoryError("Mailbox count changed during scan; retry from folder list")
    if any(type(value) is not int or value < 1 for value in raw_ids):
        raise InventoryError("Unexpected Apple Mail library ID")
    if len(set(raw_ids)) != count:
        raise InventoryError("Duplicate Apple Mail library ID")
    account = hashlib.sha256(account.encode()).hexdigest()
    identity = hashlib.sha256(",".join(map(str, sorted(raw_ids))).encode()).hexdigest()
    with db:
        last = db.execute(
            "SELECT id, membership FROM snapshots WHERE account=? AND folder=? ORDER BY id DESC LIMIT 1",
            (account, folder),
        ).fetchone()
        if last and last[1] == identity:
            return {"local_membership": count, "new_membership_snapshot": False}
        scan_id = db.execute(
            "INSERT INTO snapshots(account, folder, membership, count) VALUES (?, ?, ?, ?)",
            (account, folder, identity, count),
        ).lastrowid
        db.executemany(
            "INSERT INTO inventory VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(account, folder, mail_id) DO UPDATE SET last_snapshot=excluded.last_snapshot",
            ((account, folder, value, scan_id, scan_id) for value in raw_ids),
        )
    return {"local_membership": count, "new_membership_snapshot": True}


def preview_rows(account, expected_count, response, expected_ids=None):
    actual_account, ids, subjects, senders, reads, flags, colors = response
    if actual_account != account or any(len(column) != expected_count for column in
                                        (ids, subjects, senders, reads, flags, colors)):
        raise InventoryError("Preview account or membership changed")
    if any(type(value) is not int or value < 1 for value in ids) or len(set(ids)) != expected_count:
        raise InventoryError("Preview contains invalid or duplicate library IDs")
    if expected_ids is not None and ids != expected_ids:
        raise InventoryError("Preview IDs did not match the frozen range")
    rows = []
    for mail_id, subject, sender, read, flagged, color in zip(ids, subjects, senders, reads, flags, colors, strict=True):
        if type(read) is not bool or type(flagged) is not bool or type(color) is not int:
            raise InventoryError("Preview contains an unknown read or flag value")
        if flagged or color >= 0:
            rows.append((mail_id, not read, "protected_by_flag"))
            continue
        if not isinstance(subject, str) or not isinstance(sender, str):
            raise InventoryError("Preview contains unknown sender or subject metadata")
        domain = parseaddr(sender)[1].rpartition("@")[2].casefold()
        is_travel_news = domain in {"newsletter.trip.com"}
        is_retail_news = domain == "foodpanda.com" or domain.endswith(".foodpanda.com")
        protection = re.search(r"重要|帳單|發票|付款|訂單|退款|行程異動|驗證|登入|安全|security|invoice|refund|receipt|action required", subject, re.I)
        if not protection and (is_travel_news or is_retail_news) and re.search(
            r"折扣|限時優惠|專屬優惠|獨家優惠|抽獎|促銷|好康|discount|special offer|black friday", subject, re.I
        ):
            outcome = "promotion_candidates"
        elif not protection and is_travel_news and re.search(r"旅遊情報|旅遊靈感|旅行熱話|travel newsletter", subject, re.I):
            outcome = "newsletter_candidates"
        else:
            outcome = "unclassified"
        rows.append((mail_id, not read, outcome))
    return rows


def summarize_preview(rows):
    totals = Counter(previewed=0, originally_unread=0, protected_by_flag=0,
                     promotion_candidates=0, newsletter_candidates=0, unclassified=0)
    for _, unread, outcome in rows:
        totals["previewed"] += 1
        totals["originally_unread"] += unread
        totals[outcome] += 1
    return totals


def preview(account, expected_count, response, expected_ids=None):
    totals = summarize_preview(preview_rows(account, expected_count, response, expected_ids))
    return {**totals, "server_importance_verified": False, "eligible_for_move": 0}


def scan_preview(db, account, folder, initial, batch_size, budget, fetch):
    observed_account, count, ids = initial
    if observed_account != account or type(count) is not int or len(ids) != count:
        raise InventoryError("Ordered source snapshot does not reconcile")
    if any(type(x) is not int or x < 1 for x in ids) or len(set(ids)) != count:
        raise InventoryError("Ordered source snapshot has invalid or duplicate IDs")
    account_hash = hashlib.sha256(account.encode()).hexdigest()
    order_hash = hashlib.sha256(",".join(map(str, ids)).encode()).hexdigest()
    scope = (account_hash, folder, order_hash)
    previous = db.execute(
        "SELECT start_offset, end_offset, stats FROM preview_batches "
        "WHERE account=? AND folder=? AND ordered_membership=? ORDER BY start_offset", scope
    ).fetchall()
    legacy_end = 0
    legacy_totals = Counter()
    for start, end, data in previous:
        if start != legacy_end or not start < end <= count:
            raise InventoryError("Stored preview batches have a gap or overlap")
        values = json.loads(data)
        if values.get("previewed") != end - start:
            raise InventoryError("Stored preview count differs from its original range")
        legacy_totals.update(values)
        legacy_end = end
    current = set(ids[legacy_end:])
    verified = {
        mail_id: (mail_id, unread, outcome)
        for mail_id, unread, outcome in db.execute(
            "SELECT mail_id, unread, outcome FROM preview_messages WHERE account=? AND folder=?",
            (account_hash, folder),
        )
        if mail_id in current
    }
    totals = summarize_preview(verified.values())
    totals.update(legacy_totals)
    resumed_at = totals["previewed"]
    cursor = legacy_end
    while cursor < count and budget > 0:
        if ids[cursor] in verified:
            cursor += 1
            continue
        end = cursor + 1
        while end < min(cursor + batch_size, count) and ids[end] not in verified:
            end += 1
        rows = preview_rows(account, end - cursor, fetch(cursor + 1, end), ids[cursor:end])
        with db:
            db.executemany("INSERT INTO preview_messages VALUES (?, ?, ?, ?, ?)",
                           ((account_hash, folder, *row) for row in rows))
        totals.update(summarize_preview(rows))
        cursor = end
        budget -= 1
    processed = totals["previewed"]
    return {"snapshot_total": count, "resumed_at": resumed_at, "processed": processed,
            "remaining_in_local_snapshot": count - processed, "coverage": dict(totals),
            "server_sync_verified": False, "eligible_for_move": 0}


def state_directory(local_state):
    if local_state:
        directory = Path.home() / "Library/Application Support/MailSorter/state"
        if (directory.resolve() != directory or not directory.is_dir()
                or directory.stat().st_dev != Path.home().stat().st_dev):
            raise InventoryError("Initialize the private MailSorter state directory first")
        for name in ("apple-mail.sqlite3", "apple-mail.sqlite3-wal", "apple-mail.sqlite3-shm",
                     "apple-mail.sqlite3-journal", "apple-mail.lock"):
            if (directory / name).is_symlink():
                raise InventoryError("MailSorter state must use local files")
        return directory
    runtime = ROOT / ".runtime"
    preflight = Path.home() / ".codex/workflows/project-artifact-preflight"
    result = subprocess.run(
        [str(preflight), "--project", "自動分類信箱", "--destination", str(runtime / "apple-mail.sqlite3"),
         "--classification", "PROJECT_DATA", "--receipt", str(runtime / "preflight-apple-mail-db.json")],
        stdout=subprocess.DEVNULL, check=False,
    )
    if result.returncode:
        raise InventoryError("Project data path was not approved")
    return runtime


def run(action, folder, ordinal, limit=25, budget=4, local_state=False):
    account, rows = request("folders")
    if not isinstance(account, str) or not account:
        raise InventoryError("No usable Apple Mail account identifier")
    folders = check_folders(rows)
    if action == "counts":
        return {"folders": folders, "missing_categories": [x for x in CATEGORIES if x not in folders],
                "server_sync_verified": False}
    if folder not in folders:
        raise InventoryError("Folder was not verified on the Yahoo account")
    if action in {"preview", "scan"} and not 1 <= limit <= 100:
        raise InventoryError("Preview limit must be between 1 and 100")
    if action == "preview":
        count = min(limit, folders[folder]["local_messages"])
        if not count:
            raise InventoryError("The preview mailbox is empty")
        return preview(account, count, request("preview", folder, "1", str(count)))
    if action == "probe":
        if not 1 <= ordinal <= min(100, folders[folder]["local_messages"]):
            raise InventoryError("Probe ordinal must identify one of the first 100 locally available messages")
        keys = ("id", "subject", "sender", "sample_eligible", "content", "is_read", "flagged", "flag_index",
                "read_unchanged", "flag_unchanged", "flag_color_unchanged")
        result = dict(zip(keys, request("probe", folder, str(ordinal)), strict=True))
        if not all(result[key] for key in keys[-3:]):
            raise InventoryError("Mail state changed during the probe")
        return result
    runtime = state_directory(local_state)
    database = runtime / "apple-mail.sqlite3"
    os.umask(0o077)
    with (runtime / "apple-mail.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with sqlite3.connect(database) as db:
            db.executescript(SCHEMA)
            initial = request("ids", folder)
            if action == "scan":
                if not 1 <= budget <= 16 or initial[1] != folders[folder]["local_messages"]:
                    raise InventoryError("Invalid scan budget or source mailbox changed")
                return scan_preview(db, account, folder, initial, limit, budget,
                                    lambda lo, hi: request("preview", folder, str(lo), str(hi)))
            return store_snapshot(db, account, folder, initial, folders[folder]["local_messages"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["counts", "probe", "inventory", "preview", "scan"])
    parser.add_argument("--folder", default="INBOX")
    parser.add_argument("--ordinal", type=int, default=1)
    parser.add_argument("--limit", type=int, default=25, help="preview batch size (1–100)")
    parser.add_argument("--budget", type=int, default=4, help="maximum preview batches in one scan")
    parser.add_argument("--local-state", action="store_true", help="use the private Mac MailSorter state directory")
    args = parser.parse_args()
    try:
        print(json.dumps(run(args.action, args.folder, args.ordinal, args.limit, args.budget, args.local_state),
                         ensure_ascii=False))
    except InventoryError as error:
        print(error, file=sys.stderr)
        sys.exit(1)
    except (OSError, sqlite3.Error, ValueError):
        print("Invalid result, storage error, or another inventory is active.", file=sys.stderr)
        sys.exit(1)
