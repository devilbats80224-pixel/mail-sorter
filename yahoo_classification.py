"""Classify Yahoo headers from a reconciled, read-only Apple Mail index."""

import argparse
from collections import Counter
from contextlib import closing
from functools import lru_cache
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from email.utils import parseaddr
from urllib.parse import quote

from apple_mail_inventory import CATEGORIES, InventoryError, request, state_directory
from yahoo_reviewed_templates import REVISION, SUMMARY_DOMAINS, classify_excerpt, reviewed_matches

CLASSIFIER_VERSION = 2
SCHEMA = """
CREATE TABLE IF NOT EXISTS yahoo_header_decisions (
    account TEXT NOT NULL, folder TEXT NOT NULL, mail_id INTEGER NOT NULL,
    fingerprint TEXT NOT NULL, received INTEGER, category INTEGER NOT NULL,
    PRIMARY KEY (account, folder, mail_id)
);
CREATE TABLE IF NOT EXISTS yahoo_reviewed_pending (
    account TEXT NOT NULL, folder TEXT NOT NULL, mail_id INTEGER NOT NULL,
    fingerprint TEXT NOT NULL, revision TEXT NOT NULL,
    PRIMARY KEY (account, folder, mail_id)
);
CREATE TABLE IF NOT EXISTS yahoo_stable_decisions (
    account TEXT NOT NULL, folder TEXT NOT NULL, identity INTEGER NOT NULL,
    headers TEXT NOT NULL, category INTEGER NOT NULL,
    PRIMARY KEY (account, folder, identity)
);
CREATE TABLE IF NOT EXISTS yahoo_inbox_pending (
    account TEXT NOT NULL, mail_id INTEGER NOT NULL,
    PRIMARY KEY (account, mail_id)
);
CREATE TABLE IF NOT EXISTS yahoo_inbox_queue_initialized (
    account TEXT PRIMARY KEY
);
"""

RULES = {
    1: r"面試邀請|邀請.{0,6}面試|面談邀請|應徵結果|錄取通知|interview invitation|job offer",
    2: r"轉帳.{0,8}(成功|通知)|信用卡.{0,8}(扣款|消費|帳單)|銀行對帳單|bank statement|payment due",
    3: r"委託成交|成交回報|交易成交|股利通知|trade confirmation|order fill",
    4: r"\bpull request\b|\bworkflow run\b|CI.{0,6}失敗|\bPR run failed\b|dependency alert",
    5: r"登入異常|異常登入|新登入|驗證碼|帳號.{0,6}安全|重設密碼|verification code|new sign.in|security alert",
    6: r"訂單確認|已出貨|到貨通知|包裹.{0,6}(配送|抵達)|即將登機|航班異動|order confirmation|shipment notification|delivered",
    7: r"電子發票|發票開立|電子收據|付款收據|\binvoice\b|payment receipt",
    8: r"會員續約|訂閱續期|訂閱.{0,6}(續訂|到期)|subscription renewal|membership expiry",
    9: r"電子報|日報|新聞快訊|週報|newsletter|weekly digest",
    10: r"限時.{0,4}(折扣|優惠)|獨家優惠|專屬優惠|限時貸款優惠|折價券|滿額折|促銷|special offer|flash sale",
    11: r"聚會邀請|同學會|生日邀請|家庭聚餐|birthday invitation|family reunion",
}
PATTERNS = {category: re.compile(pattern, re.I) for category, pattern in RULES.items()}
TRAVEL_OFFER = re.compile(r"[1-9一二三四五六七八九]折起|下殺|優惠碼")
TRAVEL_OPERATIONAL = re.compile(r"登機|提醒|行程|預訂|確認|訂單|取消|退款|付款|發票|收據|驗證|安全|通知")
RETAINED_CATEGORIES = frozenset((*range(1, 9), 11))


def classify(sender, subject):
    address = parseaddr(sender or "")[1].casefold()
    text = " ".join((subject or "").split())
    return classify_group(address, text)


@lru_cache(maxsize=4096)
def classify_group(address, subject):
    if not address or "@" not in address or not subject:
        return 12
    matches = {category for category, pattern in PATTERNS.items() if pattern.search(subject)}
    domain = address.rsplit("@", 1)[1]
    if domain == "github.com" and re.search(
        r"^\[[^\]]+/[^\]]+\].*(?:\bPR\b|\bRun (?:failed|succeeded|cancelled)\b|"
        r"\bworkflow\b|\bActions\b|\bpull request\b|\bissue\b|\bpush\b)", subject, re.I,
    ):
        return 4
    matches.update(reviewed_matches(domain, subject))
    if not matches and domain == "newsletter.trip.com" and re.search(r"旅遊情報|旅遊靈感|旅行熱話", subject):
        return 9
    if domain == "newsletter.trip.com" and TRAVEL_OFFER.search(subject):
        if TRAVEL_OPERATIONAL.search(subject):
            return 12
        matches.add(10)
    return matches.pop() if len(matches) == 1 else 12


def read_headers(db, account, folder):
    mailbox_url = f"imap://{account}/{quote(folder, safe='')}"
    matches = db.execute("SELECT rowid, total_count FROM mailboxes WHERE url=? COLLATE NOCASE",
                         (mailbox_url,)).fetchall()
    if len(matches) != 1:
        raise InventoryError("Apple Mail index folder has not reconciled")
    rows = db.execute("""
        SELECT m.ROWID, m.remote_id, m.date_received, m.read, m.flagged, m.is_urgent,
               a.address, s.subject
        FROM messages AS m LEFT JOIN addresses AS a ON m.sender=a.ROWID
        LEFT JOIN subjects AS s ON m.subject=s.ROWID
        WHERE m.mailbox=? AND m.deleted=0
    """, (matches[0][0],)).fetchall()
    return rows, matches[0][1]


def inventory_headers(db, account, folder, ids):
    rows, total = read_headers(db, account, folder)
    if total != len(ids) or len(rows) != len(ids) or {row[0] for row in rows} != set(ids):
        raise InventoryError("Apple Mail message IDs changed or index scope differs")
    return rows


def observed_inbox(db, account, ids):
    rows, total = read_headers(db, account, "INBOX")
    current = set(ids)
    observed = [row for row in rows if row[0] in current]
    complete = total == len(ids) == len(rows) == len(observed)
    return observed, complete


def indexed_identities(db, ids):
    identities = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        placeholders = ",".join("?" for _ in chunk)
        identities.update(db.execute(
            f"SELECT ROWID, global_message_id FROM messages WHERE ROWID IN ({placeholders})", chunk,
        ))
    return identities


def record(db, account, folder, rows, identities=None, excerpts=None, *, complete_snapshot=True):
    account = hashlib.sha256(account.encode()).hexdigest()
    previous = {row[0]: row[1:] for row in db.execute(
        """SELECT d.mail_id, d.fingerprint, d.category, p.revision
           FROM yahoo_header_decisions AS d LEFT JOIN yahoo_reviewed_pending AS p
           ON d.account=p.account AND d.folder=p.folder AND d.mail_id=p.mail_id AND d.fingerprint=p.fingerprint
           WHERE d.account=? AND d.folder=?""",
        (account, folder),
    )}
    categories = Counter(dict.fromkeys(range(1, len(CATEGORIES) + 1), 0))
    identities = identities or {}
    occurrences = Counter(identities.values())
    stable = {identity: (headers, category) for identity, headers, category in db.execute(
        "SELECT identity,headers,category FROM yahoo_stable_decisions WHERE account=? AND folder=?",
        (account, folder),
    )}
    updates = []
    pending_updates = []
    stable_updates = []
    pending_current = set()
    received_new = revised = resolved = reused_identity = resolved_by_excerpt = 0
    flagged = retained = unread = 0
    dates = []
    for mail_id, remote_id, received, read, star, urgent, sender, subject in rows:
        if any(flag not in (0, 1) for flag in (read, star, urgent)):
            raise InventoryError("Apple Mail returned an unknown protection or read state")
        received = int(received) if isinstance(received, (int, float)) and math.isfinite(received) else None
        if received and received > 0:
            dates.append(received)
        key = hashlib.sha256(json.dumps([CLASSIFIER_VERSION, remote_id, received, sender, subject]).encode()).hexdigest()
        identity = identities.get(mail_id)
        unique = type(identity) is int and identity > 0 and occurrences[identity] == 1
        headers = hashlib.sha256(json.dumps([CLASSIFIER_VERSION, received, sender, subject]).encode()).hexdigest()
        alias = stable.get(identity) if unique else None
        seen = previous.get(mail_id)
        is_known = seen is not None and seen[0] == key
        if is_known and (seen[1] != 12 or seen[2] == REVISION):
            category = seen[1]
        elif not is_known and alias is not None and alias[0] == headers:
            category = alias[1]
            reused_identity += 1
            updates.append((account, folder, mail_id, key, received, category))
        else:
            category = classify(sender, subject)
            if category == 12 and excerpts and mail_id in excerpts:
                category = classify_excerpt(sender, subject, excerpts[mail_id])
                resolved_by_excerpt += category != 12
            if is_known:
                revised += 1
                resolved += category != 12
            else:
                received_new += 1
            if not is_known or category != 12:
                updates.append((account, folder, mail_id, key, received, category))
            if category == 12:
                pending_updates.append((account, folder, mail_id, key, REVISION))
        if unique and category != 12 and alias != (headers, category):
            stable_updates.append((account, folder, identity, headers, category))
        categories[category] += 1
        if category == 12:
            pending_current.add(mail_id)
        flagged += bool(star)
        unread += not read
        retained += bool(star or urgent or category in RETAINED_CATEGORIES)
    with db:
        db.executemany("""
            INSERT INTO yahoo_header_decisions VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(account, folder, mail_id) DO UPDATE SET
                fingerprint=excluded.fingerprint, received=excluded.received, category=excluded.category
        """, updates)
        db.executemany("""
            INSERT INTO yahoo_reviewed_pending VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(account, folder, mail_id) DO UPDATE SET
                fingerprint=excluded.fingerprint, revision=excluded.revision
        """, pending_updates)
        db.executemany("""
            INSERT INTO yahoo_stable_decisions VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(account, folder, identity) DO UPDATE SET headers=excluded.headers, category=excluded.category
        """, stable_updates)
        left_pending = 0
        if folder == "INBOX":
            initialized = db.execute("SELECT 1 FROM yahoo_inbox_queue_initialized WHERE account=?", (account,)).fetchone()
            prior_queue = {row[0] for row in db.execute("SELECT mail_id FROM yahoo_inbox_pending WHERE account=?", (account,))}
            if complete_snapshot and not initialized:
                prior_queue = {key for key, value in previous.items() if value[1] == 12}
                db.execute("INSERT INTO yahoo_inbox_queue_initialized VALUES (?)", (account,))
                add = pending_current
            else:
                add = pending_current - prior_queue
            observed_ids = {row[0] for row in rows}
            left_pending = len(prior_queue - observed_ids) if complete_snapshot else 0
            remove = (prior_queue if complete_snapshot else prior_queue & observed_ids) - pending_current
            db.executemany("DELETE FROM yahoo_inbox_pending WHERE account=? AND mail_id=?",
                           ((account, key) for key in remove))
            db.executemany("INSERT OR IGNORE INTO yahoo_inbox_pending VALUES (?,?)", ((account, key) for key in add))
    return {"new": received_new, "reused_identity": reused_identity, "reviewed_pending": revised, "resolved_pending": resolved,
            "resolved_by_excerpt": resolved_by_excerpt, "excluded_pending_outside_inbox": left_pending,
            "seen": len(rows), "classified": len(rows) - categories[12],
            "categories": dict(categories), "flagged": flagged, "retain_in_inbox": retained,
            "unread": unread, "pending": categories[12], "eligible_for_move": 0,
            "oldest_local_received": min(dates, default=None), "newest_local_received": max(dates, default=None)}


def scan():
    started = time.monotonic()
    runtime = state_directory(True)
    database = runtime / "apple-mail.sqlite3"
    source = Path.home() / "Library/Mail/V10/MailData/Envelope Index"
    os.umask(0o077)
    with (runtime / "apple-mail.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for attempt in range(4):
            try:
                return scan_once(database, source, started)
            except InventoryError:
                if attempt == 3:
                    raise
                time.sleep(0.5)


def scan_once(database, source, started):
    return classify_snapshot(database, source, started, request("ids", "INBOX"))


def classify_snapshot(database, source, started, native_inventory):
    """Reconcile a fresh native inventory before updating the local ledger."""
    account, count, ids = native_inventory
    if (not isinstance(account, str) or not account or type(count) is not int or count != len(ids)
            or any(type(i) is not int or i < 1 for i in ids) or len(set(ids)) != count):
        raise InventoryError("Apple Mail Inbox membership is inconsistent")
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=2)) as index:
        index.execute("PRAGMA query_only=ON")
        index.execute("BEGIN")
        headers, complete = observed_inbox(index, account, ids)
        identities = indexed_identities(index, [row[0] for row in headers])
        with closing(sqlite3.connect(database)) as state:
            state.executescript(SCHEMA)
            account_hash = hashlib.sha256(account.encode()).hexdigest()
            pending = {row[0] for row in state.execute("""
                SELECT d.mail_id FROM yahoo_header_decisions AS d
                LEFT JOIN yahoo_reviewed_pending AS p ON p.account=d.account AND p.folder=d.folder
                AND p.mail_id=d.mail_id AND p.fingerprint=d.fingerprint AND p.revision=?
                WHERE d.account=? AND d.folder='INBOX' AND d.category=12 AND p.mail_id IS NULL
            """, (REVISION, account_hash))}
            excerpt_ids = [row[0] for row in headers if row[0] in pending
                           and (row[6] or "").rsplit("@", 1)[-1].casefold() in SUMMARY_DOMAINS
                           and classify(row[6], row[7]) == 12]
            excerpts = {}
            for first in range(0, len(excerpt_ids), 500):
                chunk = excerpt_ids[first:first + 500]
                placeholders = ",".join("?" for _ in chunk)
                excerpts.update(index.execute(f"""
                    SELECT m.ROWID, substr(s.summary,1,800) FROM messages AS m
                    JOIN summaries AS s ON s.ROWID=m.summary WHERE m.ROWID IN ({placeholders})
                """, chunk))
            result = record(state, account, "INBOX", headers, identities, excerpts, complete_snapshot=complete)
    classify_group.cache_clear()
    return {**result, "complete_snapshot": complete, "native_inventory": count,
            "unobserved_native_ids": count - len(headers),
            "excerpt_samples": len(excerpts), "elapsed_seconds": round(time.monotonic() - started, 3),
            "server_importance_verified": False}


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    try:
        print(json.dumps(scan(), ensure_ascii=False))
    except (InventoryError, sqlite3.Error, ValueError, OSError, TypeError):
        print("Yahoo header classification could not reconcile the local index or checkpoint.", file=sys.stderr)
        sys.exit(1)
