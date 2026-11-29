"""Candidate Yahoo UID MOVE with durable intent and independent flag readback."""

from contextlib import contextmanager
from dataclasses import dataclass
import imaplib

from apple_mail_inventory import CATEGORIES
from mail_inventory import HOST, InventoryError, decode_flags, mailboxes, number_response
from yahoo_oauth import SCOPES
from yahoo_server_receipt import MESSAGE_ID, message_evidence


@dataclass(frozen=True)
class MoveIntent:
    destination: str
    # Exact message identity and the flags observed before dispatch.
    flags: dict[str, frozenset[bytes]]


@contextmanager
def imap_session(opener):
    connection = opener()
    try:
        yield connection
    finally:
        # IMAP CLOSE expunges messages; disconnect never uses CLOSE.
        try:
            connection.logout()
        except (OSError, imaplib.IMAP4.error):
            try:
                connection.shutdown()
            except (OSError, imaplib.IMAP4.error):
                pass


def select_folders(connection, destination):
    if connection.host != HOST:
        raise InventoryError("Expected a Yahoo IMAP session")
    folders = {}
    for wire, display, excluded in mailboxes(connection):
        name = "INBOX" if display.casefold() == "inbox" else display
        if not excluded and name in {"INBOX", destination}:
            if name in folders:
                raise InventoryError("Ambiguous Yahoo folder")
            folders[name] = wire
    if len(folders) != 2:
        raise InventoryError("Yahoo source and destination must exist")
    return folders["INBOX"], folders[destination]


def reconcile_move(open_reader, intent):
    """Read-only recovery of an existing intent, including after ambiguous MOVE."""
    with imap_session(open_reader) as reader:
        inbox, destination = select_folders(reader, intent.destination)
        _, source = message_evidence(reader, inbox, intent.flags)
        _, target = message_evidence(reader, destination, intent.flags)
    outcomes = {}
    for identifier, flags in intent.flags.items():
        if identifier not in source and target.get(identifier) and target[identifier][1] - {b"\\recent"} == flags:
            outcomes[identifier] = "confirmed"
        elif identifier not in target and source.get(identifier) and source[identifier][1] - {b"\\recent"} == flags:
            outcomes[identifier] = "source_only"
        else:
            outcomes[identifier] = "unknown"
    return outcomes


def guarded_move(open_writer, open_reader, destination, message_ids, *, scopes, lease, held_folders):
    """'lease' serializes the single writer and persists/rejects unresolved intent.

    Its context must cover preflight through receipt; record_intent must durably
    commit before returning. The cloud runtime must provide the lease.
    """
    if not scopes or not SCOPES.issubset(scopes):
        raise InventoryError("Verified mail-r and mail-w are required for Yahoo MOVE")
    if destination not in CATEGORIES or destination in held_folders:
        raise InventoryError("Yahoo destination is not enabled for moves")
    if (not message_ids or len(message_ids) > 500 or len(set(message_ids)) != len(message_ids)
            or any(not isinstance(value, str) or not MESSAGE_ID.fullmatch(value)
                   or any(char in value[1:-1] for char in '<>"\\') for value in message_ids)):
        raise InventoryError("Invalid or repeated Message-ID in Yahoo move")
    with lease as journal:
        with imap_session(open_writer) as writer:
            status, capabilities = writer.capability()
            if status != "OK" or b"MOVE" not in b" ".join(capabilities).upper().split():
                raise InventoryError("Yahoo IMAP MOVE capability is required")
            inbox, target_folder = select_folders(writer, destination)
            _, target = message_evidence(writer, target_folder, message_ids)
            epoch, source = message_evidence(writer, inbox, message_ids)
            if target or set(source) != set(message_ids) or not all(source.values()):
                raise InventoryError("Yahoo folder membership could not be established")
            flags = {identifier: item[1] - {b"\\recent"} for identifier, item in source.items()}
            if any(b"\\deleted" in values for values in flags.values()):
                raise InventoryError("Yahoo message is marked deleted")
            uids = {item[0] for item in source.values()}
            uid_set = ",".join(map(str, sorted(uids)))
            status, _ = writer.select(quote_folder(inbox), readonly=False)
            if status != "OK" or number_response(writer, "UIDVALIDITY") != epoch:
                raise InventoryError("Yahoo source mailbox identity changed")
            status, rows = writer.uid("FETCH", uid_set, "(UID FLAGS)")
            observed = decode_flags(rows, uids) if status == "OK" else {}
            current = {uid: frozenset(flag.lower().encode() for flag in values) - {b"\\recent"}
                       for uid, values in observed.items()}
            if len(uids) != len(source) or any(current.get(item[0]) != flags[key] for key, item in source.items()):
                raise InventoryError("Yahoo message flags changed before dispatch")
            intent = MoveIntent(destination, flags)
            journal.record_intent(intent)
            try:
                # imaplib.uid rejects unregistered extension names. xatom uses
                # the registered UID command with MOVE as its first argument.
                writer.xatom("UID", "MOVE", uid_set, quote_folder(target_folder))
            except (OSError, imaplib.IMAP4.error):
                pass  # A lost response can follow a committed move.
        try:
            outcomes = reconcile_move(open_reader, intent)
        except (InventoryError, OSError, imaplib.IMAP4.error):
            outcomes = dict.fromkeys(message_ids, "unknown")
        journal.record_receipt(outcomes)
        return outcomes


def quote_folder(wire):
    return b'"' + wire.replace(b'\\', b'\\\\').replace(b'"', b'\\"') + b'"'
