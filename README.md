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
  consecutive ranges of the current local membership that have no checkpoint.
  Each successful batch records its Apple Mail IDs and classification outcomes,
  so new mail and reordering do not invalidate those records. A batch with
  unexpected IDs or incomplete metadata leaves its checkpoint unchanged.
  Previous aggregate-only batches remain valid for their original ordered
  membership. On a Mail library rebuild, start with a fresh state and retain
  the previous database as a backup. The scan reports local coverage and
  historical flag observations, which must never authorize a server move.

For a candidate run installed on internal storage, provision a private
`~/Library/Application Support/MailSorter/state` directory and pass
`--local-state` to `inventory` or `scan`. Copy checkpoints using SQLite's
backup operation while the inventory is idle, then verify the destination
before selecting it. The local option rejects redirected state paths and does
not run the development storage preflight or use the external working tree.

`python3 -B yahoo_classification.py` reconciles the AppleScript Inbox IDs with
Apple Mail's local Envelope Index. It opens the index read-only, fetches
sender, subject, date and protection metadata in bulk, and saves only local
identifiers, hashes, dates and category numbers to the private state database.
It stops if the installed index layout or membership cannot be reconciled.
Arrival of old or newly received mail is detected from current membership, not
from its date. Results are classification decisions for the current Inbox;
the command does not move mail. Subject conflicts go to review, and Yahoo
server protection checks are required separately before any move.

Reviewed domain-and-subject templates in `yahoo_reviewed_templates.py` have
their own revision. A new revision reevaluates open decisions and preserves
decisions already reached with the same message fingerprint.
For previously unresolved reviewed domains, the classification pass can use
bounded local Apple Mail excerpts when the subject still leaves the purpose
unclear. Excerpts are evaluated in memory and are excluded from reports and
the decision database. Conflicts and indications of an account, payment, or
order action remain pending; the excerpt cannot authorize any mail move.
After a reconciled Inbox snapshot, its live pending queue excludes identities
no longer in Inbox. Historical decisions and move receipts remain intact.
Disappearance from Inbox alone cannot distinguish manual deletion, a manual
move, or a local visibility change and does not count as a successful move.
When the native Inbox identity list and local index disagree, the classifier
can process their shared identities. Partial observations never evict
unobserved pending items and do not close the daily slot.
The native Mail AppleEvent and the local SQLite classification stages can
be diagnosed separately. On macOS, even an otherwise permissive
`sandbox-exec` profile may reject the AppleEvent with `-10004`.
The same failure with and without an external-path restriction is not an
external dependency result. The classification stage can be tested under
the external-path restriction with a freshly acquired native inventory.

`python3 -B yahoo_daily.py` is the read-only candidate entry point for a
Taipei-time 08:00 slot. It records a successful aggregate observation once
per due slot and leaves a failed slot eligible for later invocation. After a
gap, the newest due invocation catches up across the current local membership.
The candidate does not install a scheduler or enable mailbox writes.

`python3 -B yahoo_batch.py plan --size 100` measures the available promotion
cohort from four reviewed sender domains. `preflight` checks the planned batch
against the live AppleScript flags without moving it. A controlled `apply` first
persists the planned identities, rechecks current protection in Apple Mail,
and issues a single mailbox move. The receipt reconciles both local folders
by stable local message identity, independently of repeated subject lines.
If the write result is unknown, use `reconcile` before any further batch.
An immediate local readback can revert during sync. A prepared batch, a local
confirmation awaiting independent Yahoo evidence, and a detected reversion all
block further writes to this destination. Planning and classification stay
available. The receipt has no server-confirmed count until an independent
verification path is available.

The adaptive Yahoo controller uses whole independently verified batches to
increase the next candidate size. Uncertain or limited observations reduce
the size and persist a backoff deadline. The independent verifier takes an
already approved Yahoo IMAP session and uses read-only folder inspection,
exact Message-ID, and header-only FETCH with PEEK. It records throughput from
operation start through completion of the server check. Mail's local index
cannot resolve the server verification gate. This installation has no
separately approved Yahoo OAuth session, so the CLI cannot unlock writes.

The read-only `yahoo_receipt_monitor.py` entry point is independent of the
daily classification slot. It looks at the saved batches and normal local
folders, keeps one latest aggregate observation in SQLite, and preserves
historical move receipts. Local membership or flag differences do not
supersede a Yahoo server receipt. With an approved independent IMAP
connection it can perform a due server check, without replaying a move.
If the macOS background process cannot open the Mail index, the monitor still
records native folder counts. It marks per-message local evidence as
unobserved and keeps the previous independent receipt.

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

### Yahoo visible folder routing

The daily candidate reports a routing plan and checks the Inbox and all twelve
classification folders for action cues. Yahoo mail can be routed to a category
folder without changing its read state or star. Category 12 receives uncertain
messages. Categories 09 and 10 remain held until separately verified.

`yahoo_route.py preflight|apply --category N --limit N` accepts an independent
Yahoo Inbox and destination snapshot via stdin. Supply an object with `source`
and `destination` arrays of subject fingerprints, unread bits and star bits
from the Yahoo list view. Both folder snapshots must be complete and match
Apple Mail. The initial apply creates a receipt before asking Apple Mail to
move anything. Collect a new Yahoo snapshot after syncing, then pass it to
`yahoo_route.py confirm --batch N`. Confirmation requires agreement on source
absence, destination presence, and unchanged flags. A pending receipt blocks
another batch; a confirmed or reverted member is never automatically replayed.
The operator must obtain fresh external evidence and must not substitute a
local Apple Mail snapshot. Without independent evidence the daily candidate
only reports the plan and the summary.

## Yahoo cloud candidate (offline until approved)

The OAuth and IMAP components are independent of Apple Mail and the local agent. Production still uses the existing transition path. The candidate includes an HTTPS callback and scheduler package. They have not been installed or activated on a cloud host.

- `yahoo_oauth.py` exchanges authorization codes and serializes token refresh through an injected credential-store transaction. The owner signs in on Yahoo and uses one-time state tied to the owner session. The registered callback must match the HTTPS endpoint exactly. The host adapter must enforce state expiry and owner access, strip callback parameters from logs, and commit replacement refresh tokens before using the returned access token.
- `yahoo_imap_move.py` uses TLS and OAuth bearer authentication. Confirm both mail scopes, require server-advertised MOVE, allow only designated category folders, keep the existing 09/10 holds, and write intent before dispatch. After either success or loss of the write response, use a separate IMAP session to verify absence from INBOX, exact Message-ID at the destination, and unchanged persistent flags. A source-only or unknown result stays queued for read-only reconciliation. Never reissue the MOVE automatically.
- `yahoo_move_journal.py` persists intents and receipts and locks one account on one host. Use a private persistent volume and one worker identity. The local file lock does not coordinate with the Mac or other cloud hosts. The production writer switch must be explicitly approved and coordinated before enabling cloud writes.
- Proposed host is a single owner-controlled Linux instance with a dedicated service identity, encrypted persistent storage, an owner-only OAuth callback, and an encrypted credential store with atomic rotation and interprocess locking. Enable only required HTTPS ingress and Yahoo OAuth/IMAP egress. Keep tokens and message data out of CI, debug output and external AI services. Store only minimal operational metadata and maintain a private, in-service summary. The candidate includes a private-volume token store and a callback and scheduler runtime. No provider resources have been provisioned.
- After Yahoo grants access, verify read and write scopes in YDN, complete owner consent, exercise token rotation, verify metadata reads, and use one approved test move with flag and independent server readback. Then test process restart, pending receipts, timeouts and a natural 08:00 Asia/Taipei run. Test this with the Mac and external drive unavailable before requesting approval to switch. Keep Yahoo native filter management a separate web-settings and natural-delivery verification. IMAP does not provide a verified native filter-management path.

Run the candidate and existing regression suite with `python3 -m unittest`.

### Linux cloud package and Google authorization

The ARM64 container is a deployment candidate. Use a dedicated service user
(UID 10001), a private encrypted persistent filesystem for `MAILSORTER_STATE`,
and a separate read-only mount for `MAILSORTER_CONFIG` and TLS files. The example
configuration contains placeholders. Store the real file only in the host's
private secret directory, readable by the service user. Do not commit it or send
it in chat. Keep deployment write flags false during acceptance. SQLite stores
private token metadata and tokens inside the encrypted volume; filesystem
encryption and backups are operator requirements, not application-layer
encryption. For a stronger disk-loss threat model use a separate encrypted data
volume with a key managed outside that volume.

`cloud_runtime serve` listens on HTTPS 8443 inside the container. Expose TCP 443
through a dedicated listener or the existing reverse proxy, preserving the public
origin. Disable query-string/access logging for OAuth callbacks at every proxy.
Use a trusted certificate for the owner-controlled host. The owner-only
`/oauth/<alias>/start` endpoint redirects to the provider, binds the state to a
Secure HttpOnly cookie and stops accepting it after 10 minutes or one use. The
registered URI is exactly `https://<host>/oauth/<alias>/callback`. For the one
Yahoo account register `/oauth/yahoo/callback`; Gmail requires one URI per alias
on the same Google web client. Bind certificate issuance and proxy configuration
to the chosen host only after the owner approves deployment.

`cloud_runtime worker` polls the durable schedule every minute and processes the
latest due 08:00 Asia/Taipei slot. Successful accounts skip repeated slots;
other accounts can recover independently. If a refresh might have been accepted
and its reply lost, the durable marker blocks reuse of the old refresh token
and the owner's next successful consent replaces it. Yahoo MOVE intents have
their own durable journal and readback. The worker uses a single-host file lock;
it cannot exclude writers on another host or Mac. The package exposes counts of
Yahoo follow-up items by folder and Gmail recent important/starred totals in its
private SQLite state. It does not send messages or store bodies. The Gmail
candidate currently examines a rolling seven-day window, so a longer outage
needs explicit catch-up. The separately callable reviewed Gmail rule path reads
all historical pages with no date limit, checks each sender and subject and
category, verifies backfilled labels, then creates and reads back the native
filter. It requires an independently reviewed template and is not called by the
worker.

Google Cloud Console owner steps:

1. Open <https://console.cloud.google.com/apis/library/gmail.googleapis.com>
   in the chosen owner project and click Enable. Do not add paid resources.
2. Open <https://console.cloud.google.com/auth/branding>, complete app identity
   and contact information, then use Audience to set External and add the four
   actual accounts as test users for the initial consent trial.
3. Open <https://console.cloud.google.com/auth/scopes> and add
   `https://www.googleapis.com/auth/gmail.modify` and
   `https://www.googleapis.com/auth/gmail.settings.basic`. The adapter limits
   writes to label and filter operations even though Google grants wider scopes.
4. Open <https://console.cloud.google.com/auth/clients>, create a Web application,
   and add all four exact callback URLs after the approved hostname is ready.
   Configure an independent alias for each account with its expected address.
   Keep the client secret in the host's approved secret storage.
5. Open each deployed owner-only start URL and explicitly choose its account.
   The callback checks Gmail's returned profile before storing the grant.
   Workspace access may need school administrator approval. External Testing
   Gmail refresh tokens expire after seven days. A transition to unattended
   operation requires confirming Google publishing/verification requirements,
   successful consent and actual renewal beyond the Testing limitation.

Run the synthetic Linux checks with the container disconnected from the network:

```sh
docker build --platform linux/arm64 -t local/mailsorter-candidate .
docker run --rm --network none --read-only --tmpfs /tmp:rw,noexec,nosuid,size=32m \
  --cap-drop ALL --security-opt no-new-privileges --memory 256m --cpus 0.5 \
  --pids-limit 64 --entrypoint python local/mailsorter-candidate -m unittest -q
```

The tests use a real TLS listener with a locally trusted synthetic certificate,
a synthetic OAuth response, synthetic Yahoo IMAP responses, and an in-process
Gmail API fixture. Provider permissions, public TLS, natural cloud scheduling
and live Yahoo behavior are separate acceptance gates.

### Candidate acceptance and account setup

`compose.candidate.yml` defines a separate project, loopback-only HTTPS
listener, one worker, non-root service identity and bounded resources. Use two
existing private directories, one on an encrypted persistent filesystem and
one for the read-only config and certificate. Install no component until
approved. A reverse proxy rule and domain must be chosen after the host
read-only survey. Use the loopback port only through that approved proxy, keep
mail writes disabled during candidate acceptance, and leave unrelated Docker
projects alone.

Gmail runs three overlapping checks: new messages since the last committed
checkpoint (at least three days), every page of the current INBOX regardless of
age, and marked messages including ones already archived or classified. A
newly enrolled account starts with its three-day window plus full INBOX. The
worker stores the checkpoint only after that account's operations are read
back. Operator-reviewed Gmail corrections keep system flags. Reviewed Gmail
rules query every historical page before publishing the exact filter.
Unknown or potentially misclassified messages may get a local model proposal,
and proposals do not change mailbox contents.

The latest private per-account summary is available through the authenticated
HTTPS `/summary` endpoint. Keep database and backups encrypted. Each entry
contains subject, sender, timestamp, category action and an explicit due date
when the subject or available Gmail snippet shows one. No mail body is stored.
Yahoo deadlines in body-only text and Gmail deadlines outside the available
snippet merit manual follow-up. The optional `notification` config object accepts
an owner-approved HTTPS ntfy topic URL, a publish token, and the HTTPS summary
URL. The notice contains a generic link only. Keep notifications disabled until
a destination is approved: the server's 2xx indicates acceptance, and device
delivery is a separate check. Ambiguous deliveries remain in the journal to
avoid duplicates.

For optional local inference, use a loopback Ollama sidecar sharing only the
worker's network namespace, select a local model through `exception_model`,
disable Ollama cloud mode, pin the approved model manifest, and limit model
resources separately. The fixed client passes only subject and sender domain.
Qwen2.5 0.5B Instruct Q4_K_M is an Apache-2.0 candidate, ~398 MB on disk. Its
acceptance requires representative accuracy, memory and latency on the A1
before enabling it. No hosted inference fees apply to the local model;
VM CPU, storage, and network usage still need accounting.

For four Gmail accounts, one External project is suitable for bounded consent
testing and can be considered for In production under Google's limited-audience
exception if eligible. External Testing cannot provide a long-lived Gmail
refresh grant. Personal mode is another documented option for the creator
only, so four separate owner projects would be necessary for that route.
Check the Workspace administrator policy independently for the school
account. See Google's [Audience settings](https://support.google.com/cloud/answer/15549945)
and [verification exceptions](https://support.google.com/cloud/answer/13464323).
