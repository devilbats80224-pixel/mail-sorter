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
- `python3 -B apple_mail_inventory.py scan --limit 25 --budget 2` processes
  consecutive ranges of a frozen local membership. Only reconciled ranges
  advance the checkpoint. Rerunning with the same ordered membership resumes
  after the last verified range, including if the batch size is reduced.
  Coverage is scoped to that local snapshot and does not prove full Yahoo sync.

Apple Mail counts measure the local view. A sync in progress or an uncorroborated
stable count is not proof of complete server coverage. This interface contains
no mailbox mutation code. Importance mapping, round-trip moves and unattended
execution require a separate live acceptance check.

### Thunderbird comparison

An independently authorized Thunderbird profile can compare normal Yahoo IMAP
with the export host documented by Yahoo. On this Mac, the diagnostic launcher
uses a verified Mozilla bundle under the project's ignored runtime directory.
It creates an isolated profile and disables automatic mark-as-read. The owner
completes Yahoo's OAuth sign-in. Use IMAP, SSL/TLS, port 993 and OAuth2. First
measure the export host `export.imap.mail.yahoo.com` against the existing Apple
Mail and Yahoo web view. To establish a server limit, compare both hosts in
matching client configurations and record counts, oldest/newest dates and
existing nonempty categories. The launcher never reads the profile's secrets.

If Thunderbird's automatic setup selects AOL, keep that profile out of the
comparison. The separate, incoming-only Yahoo export profile can be prepared
locally with `prepare_thunderbird_export.py` after storage preflight. It uses the
existing Apple Mail Yahoo address without printing it or reading credentials.
Launch it with `run-thunderbird-yahoo-export.command` and complete the official
Yahoo OAuth prompt. Its server is preselected, automatic mark-as-read is
disabled, and no SMTP identity is configured. Authentication and complete
historical counts still require live verification.
