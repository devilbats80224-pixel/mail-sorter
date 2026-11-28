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

## Apple Mail OAuth path

When Yahoo is already connected through macOS Internet Accounts, the inventory
can read from Apple Mail's existing account without opening the credentials.
Run this interface on the Mac with the project launcher:

- `python3 -B apple_mail_inventory.py counts` reads local counts for the twelve
  known categories and recognized system folders.
- `python3 -B apple_mail_inventory.py inventory --folder INBOX` snapshots the
  current local membership. Stable local membership is deduplicated. It uses
  Apple Mail library IDs, which are not IMAP UIDs and must not be assumed stable
  across a Mail library rebuild.
- `python3 -B apple_mail_inventory.py probe --ordinal N` checks whether selected
  properties and a recognizable newsletter's plain-text content are available.
  The output contains booleans and flag state, without message text.
- `python3 -B apple_mail_inventory.py preview` counts limited, provisional
  category candidates using the first 25 local messages by default. It neither returns
  private message text nor makes a candidate eligible for a move.

Apple Mail counts measure the local view. A sync in progress or an uncorroborated
stable count is not proof of complete server coverage. This interface contains
no mailbox mutation code. Importance mapping, round-trip moves and unattended
execution require a separate live acceptance check.
