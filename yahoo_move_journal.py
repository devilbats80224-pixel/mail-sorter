"""Durable Yahoo MOVE journal for one worker host and one account."""

from contextlib import closing, contextmanager
import fcntl
import json
from pathlib import Path
import sqlite3

from mail_inventory import InventoryError
from yahoo_imap_move import MoveIntent

SCHEMA = """
CREATE TABLE IF NOT EXISTS yahoo_cloud_move (
    id INTEGER PRIMARY KEY,
    destination TEXT NOT NULL,
    flags TEXT NOT NULL,
    receipt TEXT,
    complete INTEGER NOT NULL DEFAULT 0
);
"""


class MoveJournal:
    def __init__(self, db):
        self.db = db

    def record_intent(self, intent):
        if self.pending():
            raise InventoryError("An earlier Yahoo MOVE still requires reconciliation")
        flags = {identifier: sorted(flag.decode("ascii") for flag in values)
                 for identifier, values in intent.flags.items()}
        with self.db:
            self.db.execute("INSERT INTO yahoo_cloud_move(destination, flags) VALUES (?, ?)",
                            (intent.destination, json.dumps(flags)))

    def pending(self):
        row = self.db.execute("SELECT destination, flags FROM yahoo_cloud_move WHERE complete = 0").fetchone()
        if row is None:
            return None
        destination, flags = row
        return MoveIntent(destination, {key: frozenset(flag.encode("ascii") for flag in values)
                                       for key, values in json.loads(flags).items()})

    def record_receipt(self, outcomes):
        pending = self.pending()
        if (pending is None or outcomes.keys() != pending.flags.keys()
                or any(value not in {"confirmed", "source_only", "unknown"} for value in outcomes.values())):
            raise InventoryError("Yahoo receipt does not match the pending MOVE")
        # A source-only observation can be propagation lag. Keep the intent
        # pending for later reconciliation, with no automatic replay.
        complete = all(value == "confirmed" for value in outcomes.values())
        with self.db:
            self.db.execute("UPDATE yahoo_cloud_move SET receipt = ?, complete = ? WHERE complete = 0",
                            (json.dumps(outcomes), complete))


@contextmanager
def move_lease(path, *, reconcile=False):
    """Serialize one account on a private persistent volume across restarts."""
    path = Path(path)
    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise InventoryError("Another Yahoo cloud worker is active") from None
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA synchronous = FULL")
            db.executescript(SCHEMA)
            journal = MoveJournal(db)
            if not reconcile and journal.pending():
                raise InventoryError("An earlier Yahoo MOVE still requires reconciliation")
            yield journal
