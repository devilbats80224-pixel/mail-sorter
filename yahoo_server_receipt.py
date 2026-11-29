"""Independently match planned messages through an approved Yahoo IMAP session."""

from email import policy
from email.parser import BytesParser
import re

from mail_inventory import InventoryError, examine, mailboxes, number_response

MESSAGE_ID = re.compile(r"<[!-~]{1,250}>")
FETCH = re.compile(rb"\bUID (\d+)\b.*?\bFLAGS \(([^)]*)\)|\bFLAGS \(([^)]*)\).*?\bUID (\d+)\b", re.I)
PROTECTED = {b"\\seen", b"\\flagged", b"\\deleted", b"$important", b"\\important",
             b"$junk", b"\\junk", b"$phishing", b"$notjunk"}


class ReadLimit(InventoryError):
    """Yahoo explicitly refused a read because of rate limiting."""


def check_limit(rows):
    for entry in rows or ():
        if isinstance(entry, bytes) and re.search(rb"rate[ -]?limit|too many requests|\[LIMIT\]", entry, re.I):
            raise ReadLimit("Yahoo limited the independent verification")


def verify_messages(connection, destination, message_ids):
    if getattr(connection, "host", None) != "imap.mail.yahoo.com":
        raise InventoryError("Expected a separately authorized Yahoo IMAP connection")
    if (not message_ids or len(message_ids) > 500 or len(set(message_ids)) != len(message_ids)
            or any(not isinstance(value, str) or not MESSAGE_ID.fullmatch(value)
                   or any(c in value[1:-1] for c in '<>"\\')
                   for value in message_ids)):
        raise InventoryError("Invalid or repeated Message-ID in verification plan")
    if destination in {"INBOX", "Inbox"}:
        raise InventoryError("Yahoo verification requires a distinct destination")
    listed = {}
    for wire_name, display, excluded in mailboxes(connection):
        if not excluded and display in {"INBOX", "Inbox", destination}:
            name = "INBOX" if display in {"Inbox", "INBOX"} else display
            if name in listed:
                raise InventoryError("Duplicate Yahoo folder display name")
            listed[name] = wire_name
    if set(listed) != {"INBOX", destination}:
        raise InventoryError("Both Yahoo folders must be independently visible")
    source = find_matches(connection, listed["INBOX"], message_ids)
    target = find_matches(connection, listed[destination], message_ids)
    confirmed = set()
    source_only = set()
    for value in message_ids:
        if value not in source and target.get(value) is True:
            confirmed.add(value)
        elif value not in target and source.get(value) is True:
            source_only.add(value)
    return {"confirmed": frozenset(confirmed), "source_only": frozenset(source_only),
            "unknown": frozenset(set(message_ids) - confirmed - source_only)}


def find_matches(connection, folder, message_ids):
    _, evidence = message_evidence(connection, folder, message_ids)
    return {identifier: bool(item and not PROTECTED.intersection(item[1]))
            for identifier, item in evidence.items()}


def message_evidence(connection, folder, message_ids):
    epoch, _, _ = examine(connection, folder)
    matches = {}
    for expected in message_ids:
        status, rows = connection.uid("SEARCH", None, "HEADER", "Message-ID", f'"{expected}"')
        if status != "OK" or len(rows) != 1 or rows[0] is None:
            check_limit(rows)
            raise InventoryError("Yahoo Message-ID search failed")
        if not rows[0]:
            continue
        uids = rows[0].split()
        if len(uids) != 1 or not uids[0].isdigit() or not 0 < int(uids[0]) < 2**32:
            matches[expected] = None
            continue
        status, records = connection.uid("FETCH", uids[0], "(UID FLAGS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
        literals = [row for row in records if isinstance(row, tuple) and len(row) == 2]
        if status != "OK" or len(literals) != 1:
            check_limit(records)
            matches[expected] = None
            continue
        descriptor, header = literals[0]
        match = FETCH.search(descriptor)
        headers = BytesParser(policy=policy.default).parsebytes(header, headersonly=True)
        flags = (match[2] if match and match[2] is not None else match[3] if match else b"").lower().split()
        if match and (match[1] or match[4]) == uids[0] and headers.get_all("Message-ID") == [expected]:
            matches[expected] = (int(uids[0]), frozenset(flags))
        else:
            matches[expected] = None
    if number_response(connection, "UIDVALIDITY") != epoch:
        raise InventoryError("Yahoo folder changed identity during verification")
    return epoch, matches
