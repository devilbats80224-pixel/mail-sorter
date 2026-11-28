# Yahoo Mail inventory

A local Yahoo IMAP inventory that reads mailbox names, message UIDs and flags.
The initial stage contains no write commands for Yahoo or SMTP. It does not need
a browser session. The account holder enters a Yahoo app password through a hidden
Terminal prompt. Runtime data and credentials must stay out of Git.

The inventory excludes the server's Trash and Junk folders from mail reads. It
records each folder's UIDVALIDITY and individual UIDs in a local SQLite file.
Incomplete batches can resume without repeating successful fetches. A changed
UIDVALIDITY will stop the scan and preserve the existing ledger. New mail or
concurrent folder changes are reported as a reconciliation gap. Previously
recorded flags are values observed at fetch time. Any future writer must check
the latest flags immediately before a mutation.

Run synthetic tests with `python3 -B -m unittest -v`. A real account inventory
and server-side counts require interactive authorization. Message classification,
movement and scheduling are separate stages that require real mailbox evidence.
