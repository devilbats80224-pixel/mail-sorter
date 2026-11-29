"""Run the Yahoo read-only candidate once per due Taipei slot."""

from contextlib import closing
from datetime import datetime, time, timedelta
import fcntl
import json
import os
import sqlite3
import sys
from zoneinfo import ZoneInfo

from apple_mail_inventory import InventoryError, state_directory
from yahoo_classification import scan
from yahoo_route import plan, summary

TAIPEI = ZoneInfo("Asia/Taipei")
SCHEDULE_TIME = time(8)
SCHEMA = """
CREATE TABLE IF NOT EXISTS yahoo_daily_observations (
    slot TEXT PRIMARY KEY, observed_at TEXT NOT NULL, result TEXT NOT NULL
);
"""


def due_slot(now):
    if now.utcoffset() is None:
        raise ValueError("Daily execution requires an explicit time zone")
    local = now.astimezone(TAIPEI)
    return (local.date() - timedelta(days=local.time() < SCHEDULE_TIME)).isoformat()


def execute(db, now, classify):
    slot = due_slot(now)
    latest = db.execute("SELECT MAX(slot) FROM yahoo_daily_observations").fetchone()[0]
    if latest is not None and latest >= slot:
        return {"slot": slot, "status": "already_observed"}
    result = classify()
    if result.get("complete_snapshot") is False:
        return {"slot": slot, "status": "partial_observation", **result}
    with db:
        db.execute("INSERT INTO yahoo_daily_observations VALUES (?, ?, ?)",
                   (slot, now.isoformat(), json.dumps(result, ensure_ascii=False)))
    return {"slot": slot, "status": "read_only_observation", **result}


def run():
    runtime = state_directory(True)
    lock_path = runtime / "yahoo-daily.lock"
    if lock_path.is_symlink():
        raise InventoryError("Daily candidate lock must be on local storage")
    os.umask(0o077)
    with lock_path.open("a") as lock, closing(sqlite3.connect(runtime / "apple-mail.sqlite3")) as db:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db.executescript(SCHEMA)
        result = execute(db, datetime.now(TAIPEI), scan)
        return {**result, "routing_plan": plan(), "important_summary": summary()}


if __name__ == "__main__":
    try:
        print(json.dumps(run(), ensure_ascii=False))
    except BlockingIOError:
        print("Yahoo observation is already active.", file=sys.stderr)
        sys.exit(1)
    except (InventoryError, OSError, sqlite3.Error, TypeError, ValueError):
        print("Yahoo observation failed; schedule slot remains open.", file=sys.stderr)
        sys.exit(1)
