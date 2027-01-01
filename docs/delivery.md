# Rehearse delivery

From the repository root with Python 3.11 or later, install the package in a virtual
environment. Use a fresh private directory. All delivery commands here use FakeMailbox.

```sh
python -m pip install -e .
sdr demo --data-dir .sdr-demo --profile profiles/corvino-labs
sdr demo --data-dir .sdr-demo --profile profiles/corvino-labs
```

Both runs print JSON with `status` equal to `sent`, the same nonempty `threadId` and
`sentCount` equal to 1. The first run prints `dispatched` equal to 1 and the second 0.
The demo seeds one fictional restaurant, activates its own directory once and fixes the
clock at 10 am in Rome on 1 February 2027. The default draft is offline. The CRM ledger,
receipt journal and lane state persist between processes. The fake mailbox itself is in
memory. The second run selects the next lane and cannot start another first contact.

## Optional remote model rehearsal

Use another empty directory, the original example profile, Git and an authenticated
Codex CLI with a file-based login. This sends a fixed fictional writing brief to
`gpt-6.3-astra` and can consume model quota. Mail still goes only to FakeMailbox.

```sh
sdr demo --runtime codex --data-dir .sdr-demo-gpt --profile profiles/corvino-labs
sdr demo --runtime codex --data-dir .sdr-demo-gpt --profile profiles/corvino-labs
```

The first invocation needs a draft. The second reuses the recorded outcome without a
second model call. The CLI runs from an empty temporary repository with a separate home
and a read-only sandbox. Its login is linked outside that repository. Shell, apps,
plugins, image tools, web search and delegation are disabled. The adapter rejects
unexpected events and accepts a single text answer. A failed or invalid answer never
authorizes a send. File symlinks must be available for this optional rehearsal.

## Local simulation controls

Keep simulations separate from other installations. Begin with an empty directory.
All commands below except activate and suspend take `--data-dir DIR --profile PROFILE`.
The scheduler switches take `--state-dir DIR` pointing to that same directory.

| Command | Effect |
| --- | --- |
| `configure` | Bind or update the trusted administrative profile. A rule change stops ready drafts. |
| `activate` / `suspend` | Allow or prevent dispatch. |
| `ingest` | Scan the simulated sender's Sent folder and all monitored inboxes. Prints `ingested`, `quarantined` and, in `held`, the mailbox, folder, UIDVALIDITY, UID and reason of each held message. Only a complete scan with an empty quarantine certifies freshness. |
| `release --mailbox M --folder F --uid-validity V --uid U --reason TEXT` | Release one held message after a person read it in the mailbox. The ledger keeps the reason. See [releasing a hold](#releasing-a-hold). |
| `close-set-aside --message-id ID --evidence TEXT` | Close the review of a [message set aside](#messages-set-aside) after a person read it in the mailbox. |
| `queue` | Show eligible targets and existing prepared IDs using the current host clock. |
| `prepare --payload JSON` | Apply a local prepare_step payload. Add `--reply` for prepare_reply. See [field definitions](operations.md). |
| `reserve --outreach-id ID` | Recheck the queue, reserve and dispatch one ready draft to FakeMailbox, then record its outcome. |
| `outcome --outreach-id ID` | Reconcile local acceptance evidence. It takes no user-supplied receipt or status. |
| `close-from-copy --outreach-id ID` | Close an uncertain send from its Sent copy after a person checked it. See [closing from a Sent copy by hand](#closing-from-a-sent-copy-by-hand). |
| `cycle` | Sync, reconcile and run at most one lane, using a local prepared draft or the fixed example briefs for steps 1–3. Research and missing drafts stop for operator work. Use `--report local` or `--report send` for the daily owner report. |

The manual commands never seed prospects. Use the existing CRM commands to add a
fictional prospect and dossier. For inbound simulations, inject messages into a shared
FakeMailbox with its Python `deliver` method before calling `Delivery.cycle`. Each new
CLI process starts with empty folders and a new UIDVALIDITY, so saved cursors never apply to it. The snapshot-only scheduler command `run` does
not dispatch mail.

## Daily owner report

By default, the replies lane still flags a due report for the operator. With
`cycle --report local`, the host also saves `reports/YYYY-MM-DD.txt` privately.
The report itself makes no mailbox calls in this mode. The normal cycle still
syncs mail for other work. Use `cycle --report send` on each scheduled run to
let the host handle the report and remove it from replies work. The CLI uses
FakeMailbox. A Python host can pass `report_mode=ReportMode.SEND` to `Delivery`.

On active workdays, the half-hour window starts at the profile's local report
time. Under the cycle lock, even during a model quota pause, the host saves
the first snapshot atomically before accessing mail. It never refreshes that
file. The status reflects the previous scan. Missing, stale or quarantined
mail and unknown inbound counts mark it incomplete. Other lanes may still
run after this step. The report itself uses no model.

The host searches all pages of Sent before dispatch and again after sending.
One copy must match the day's subject, configured sender and sole owner.
A conflicting copy, duplicate proof headers, Cc or Bcc stops the cycle for
review. The owner, owner mailbox and report destination must agree.
Only verified evidence records the day in the CRM.
With the text the host saves `reports/YYYY-MM-DD.notes.json`, the owner notes that
the report lists. Once the day is recorded, those notes are confirmed with its receipt,
also by a later run after a crash.

Keep the reports directory and journal with the CRM. A day in
`report_attempts` without a recorded report means delivery is uncertain.
Run the same mode again within the window to look for late evidence. The
journal prevents a second submission even after a crash. If the provider
does not file a Sent copy, or the window ends, investigate manually. Never
delete an attempt to retry.

## Stop alerts

A host that runs `Delivery.cycle` on a schedule can warn a person when the agent
stops. Add `[alerts]` to `profile.toml` and adopt the updated rules:

```toml
[alerts]
channel = "mail"              # or "file"
to = "ops@corvino-labs.example"  # mail only
```

The `mail` channel sends from the adopted send mailbox to `to`, and sends nothing
while the mail binding names another one. The `file` channel appends
one JSON line per message to `alerts.jsonl` in the data directory and sends nothing.
Without `[alerts]` the host records nothing. The channel and the recipient live in
the profile only, and the host uses them once adopted: an edit nobody adopted
changes nothing. The recipient cannot be the send mailbox or a read-only one, whose
reader would take the alert for inbound mail.

After every run the host judges its outcome. Inside the working hours (the reply
window when the profile has one, every day, since replies run every day; otherwise
the send window on workdays) these are stops. As a fault of their lane: `blocked`,
`failed` for a timeout, an input that cannot be encoded or another reason of one run,
and an error raised while the lane's work runs. As a fault everywhere: `failed` for a
sign-in, network or configuration fault, an error the cycle raises outside a lane's
work, a suspension that follows a failed sign-in, and mail
the scans could not read, that is a message held in quarantine for longer than the
hour the reader takes to set it aside or, with nothing held, no complete scan for two
hours. A message that will be set aside is announced on its own, not as a stop.

A `blocked` run whose host answer only says that nothing is permitted now, that a
person must act first or that the send window is closed is healthy for its lane. A
model answer with the same words is still a stop, and so is a research run that had
work and lost it, for example to an answer that cannot be read. A stop stays open
while any of its faults does. A lane's fault ends when that lane runs well:
`completed`, or one of those host answers. A fault everywhere ends with any run that
gets past the scan, `stalled` and `running` included, but those two end no lane's
fault. `idle` and `reserved`, which run no lane, end every fault. A lane's fault
whose work goes away, for example a reply answered by hand, stays open until one of
those runs. Time outside the working hours, a suspension a person chose, a usage
pause and a usage limit only stop the count: an open stop stays open. A `busy` run
belongs to another run and is not judged. A run whose alerts a slower run is still
sending waits up to a minute for it.

Only time between two runs of the same local day, with the stop open, counts. After
one hour of it the host sends one alert with the time the stop began, its minutes
and its reason codes. When the agent runs again it sends a short notice, and says so
if the alert was not confirmed delivered. A stop that alternates reasons sends one
alert.

Each message set aside by the mail reader (see below) is announced once with its
CRM message ID, by the next judged run. When more than ten messages wait on a
failing channel the oldest are dropped, counted in `dropped` in `alert.json`, and a
dropped set-aside notice is not sent again. Close it with `close-set-aside`. One closed
and set aside again is announced again.

A send left uncertain for over an hour is announced the same way, once with its
outreach ID, by any run at any hour, holidays included, when it answers a prospect or
when human mail from its recipient arrived after the reservation. While it stays open
that mail reaches no queue. It is no stop: the agent goes on working. See
[closing from a Sent copy by hand](#closing-from-a-sent-copy-by-hand).

The texts carry outcome codes, times and CRM message IDs only: no mail text,
sender or prospect data. Each message has a code, such as `AL20270201110000B3`, in
its subject and Message-ID: the time, the kind and a serial number. The host saves
each try in `alert.json` before sending. When a try has no answer, the next run looks for the code in Sent and sends again
only if Sent was read and the copy is still missing five minutes after the try.
An unreadable Sent folder never leads to a second copy. A provider that files no
Sent copy cannot tell a lost answer from a refused send, so the alert may then
arrive twice: a second copy is better than none. A channel fault, or a fault
of the alerts themselves, goes into `alert.json` and never stops the cycle.

Alerts go out while the agent is suspended, so a stop after a failed sign-in is
heard. Messages go out in order: one the channel keeps failing on, for example
because Sent holds a copy with cut headers, holds the later ones until it is fixed,
and `lastError` in `alert.json` says why. A run whose watch waits more than a minute
for a slower one is not judged, and leaves no trace.

The host can only alert from a cycle that runs. Watch the scheduler separately.

## Mailbox scans and quarantine

A scan reads each folder from its saved cursor, one page at a time. The cursor
moves only after the page is in the ledger. A message that cannot be saved does
not stop the scan. Its mailbox, folder and UID go into the `quarantine` table of
`receipts.sqlite3` with a fixed reason and no message text. The reason is
`incomplete` when the sender, the date with its timezone or the Message-ID is
missing, when the Message-ID is repeated, the senders differ or the headers are cut,
or when the full body of a Sent copy or of a possible delivery report is missing. It is `rejected` when the CRM refuses the
message.

A source must set `body_truncated` for every preview, even one that looks like a
complete request. IMAP sets it after checking the raw byte count, for damaged MIME,
an unknown charset, oversized text and duplicate evidence headers. A guessed
charset decode is only a preview. Rereading such a message gives the same result,
so a hold would stop every send for good. An incoming message whose text cannot be
verified is therefore saved with an empty body and `bodyUnverified`. It waits in
`replies` for review with the evidence "the text or a repeated header could not be
verified". Another repeated header, such as Date or Subject, enters the same way,
dated by its first value. Read it in the mailbox. The review halts the sequence of
the prospects it holds, like any review, and stops nothing else. A message linked
to no prospect holds only those it may come from, by sender address or company,
and may hold none.
A piece of text never confirms an opt-out. If a later rescan reads the same message
whole, the first reading stands. A Sent copy proves our own send, so an unverified
one stays in quarantine, and so does a possible delivery report: its failed
recipient must be stopped from a whole reading. A `multipart/report` of type
`delivery-status` counts even when its status cannot be parsed. A complete message that is empty, has only attachments or
lost some characters is saved and waits in `replies` for review. It does not stop
other sends.
A delivery report supplies the final recipient and status from each DSN block.
Conflicting copies of a stored Message-ID stay in quarantine. The original
classification and suppression remain in force.
Mail the send mailbox writes to itself sits in Sent and in its inbox under one
Message-ID. The first copy read stands and the other is skipped without a hold.
An incoming message that is complete except for an automatic header or subject,
with no text at all, waits in `replies` for review with the evidence "an
automatic reply without text". A person may be behind it. It halts the sequences
it is linked to, like any review. So does an automatic reply whose text refuses,
such as "not interested", with the evidence "a refusal in an automatic reply". It
blocks nobody: whoever reads it records a refusal with `suppress_recipient`,
then closes the review with `resolve_non_commercial`, as for a mere notice. A stop
in an automatic reply is an opt-out, as in any other mail. A subject such as
"Re: Automatic reply" belongs to whoever answers the automatic reply, so only a
header or the text can mark that message as automatic.

Every scan starts by clearing the recorded sync time. It records a new one only
after it reads every folder to the end and leaves nothing in quarantine. Until
then `reserve` is refused, including a reserve sent directly to the store inside
the freshness window of an earlier scan. A scan that fails or loses its process
therefore blocks sending until a later scan completes.

Each scan reads new pages in all monitored folders before retrying old holds.
The journal moves each hold to the back before fetching it, so an interruption
leaves the next hold first in line. A message that now reads
correctly is ingested and released. A message that is no longer in the folder is
released as well. A message that stays unreadable is set aside after an hour, or
released by a person, as described below. Moving it out of the scanned folder also
releases it. Holds of a mailbox that the profile no
longer monitors are dropped at the next scan.

Only one scan runs at a time per data directory. A second scan stops at once
and changes nothing. A scan that finds no
new mail adds no messages. A changed UIDVALIDITY restarts that folder from its
first message, and the ledger ignores the copies it already holds. The Sent
folder is also read from the start while an attempt has no receipt. A page that
repeats, reorders or skips UIDs stops the scan.

### Messages set aside

An incoming message held as `incomplete` reads the same on every retry. The
journal records when a scan first held it. For the first hour it stays in
quarantine and blocks every send, as before. After that hour the scan sets it
aside if it has exactly one valid sender and the reader of its mailbox proves it
works: in the same scan it read another message of that mailbox with its whole text,
or it rereads whole one of the first five messages of that folder that the CRM
already holds. A whole reading in another mailbox proves nothing. If every message
comes back incomplete or cut, the reader is at fault and no message is set aside.

A message set aside enters the CRM with its sender only: no subject, text,
recipients, thread or date from the message. It is dated when the scan first held
it. It waits in `replies` for review with the evidence "set aside after an hour
unreadable: read it in the mailbox", and leaves the quarantine, so the next
complete scan restores freshness. Until a person closes the review, nothing goes to
the sender's mailbox, its `+tag` variants or any address at the sender's mail domain,
the names under it or the names above it. Every prospect with such a contact or
website is held as well, and gets nothing at any address, answers included. With a
domain listed in `caps.shared_domains`, only the mailbox is held. The text is never
read, so no stop or erasure is taken from it.

Only a person closes the review. `resolve_non_commercial` and `confirm_reply` refuse
it, so the model cannot. Read the message in the mailbox. If it asks to stop, record
that with the `suppress_recipient` command first. Then run `close-set-aside` with the
message ID and what you read, or call `Delivery.close_set_aside`. HTTP and model
inputs cannot send `close_set_aside`, and the model cannot change the contacts or
website of a held prospect. A reread of the folder from the start finds the message
again. It waits another hour and leaves again, with no second review unless the
folder's UIDVALIDITY changed.

A Sent copy, a possible delivery report and a message without exactly one valid
sender are never set aside, nor is mail from one of our own mailboxes, nor is a
message with cut headers: what was cut may hide
another sender or a report. Neither is a message first held as `rejected`, even if a
later reread finds it incomplete. They stay in
quarantine until a person releases them.

### Releasing a hold

Read the held message in the mailbox first. If it asks to stop, or reports a failed
recipient, record that with `suppress_recipient`. Then run `release` with the
values that `ingest` prints and a reason. The host records the reason in the
ledger as `release_mail_hold` and drops the hold. Running `release` again for a
message held again at the same place keeps the first recorded reason. Nothing of the message enters the
CRM. HTTP and model inputs cannot send this command. A Python host calls
`Delivery.release_hold` with the same values.

## Recovery and trust

The host supplies the recipient, step, command ID, clock and attempt ID. Only the
outreach lane may request model copy for prepare_step. The CRM renders and hashes the
message. A replay, an open attempt or a stale revision never authorizes delivery.
The writer lock covers the final authorization check, transport and receipt save.
Provider latency therefore delays other writers. The model runs outside this lock.

Keep `state.json`, backups and `receipts.sqlite3` together in the private directory.
The journal also holds the scan cursors. Each cursor names the newest ledger entry
of the scan that saved it. If the current `state.json` lacks that entry, the next
scan drops every cursor and reads all folders from the start, so restoring an older
backup cannot skip mail. A cursor is tied to the mailbox address, not to its server.
Delete the `cursors` rows if an address moves to another mail server.
After a crash run the cycle again. A journaled receipt can complete a pending outcome.
Without a journaled receipt, a scan closes the attempt from its Sent copy when all of
these hold:

- exactly one Sent message has the attempt's Message-ID, or its recipient, subject and body
- sender, recipient, subject, body, reply headers and thread match, with no Cc or Bcc
- the copy is dated between the reservation and the scan
- every folder was read and the quarantine is empty
- nothing about the prospect changed after the reservation: no mail from or to its contacts
  or company, no bounce without a recipient, no change of stage, deal, experiment,
  suppression or erasure, and no other send

Mail that cannot be an answer does not count: an automatic reply, and administrative,
non-commercial or review mail that someone read in full and dismissed. A message set aside
or with a cut text still counts after its review.

The result equals an outcome recorded at once. The acceptance time comes from the Date
header, so it has whole seconds. In every other case the attempt stays unknown, including
loss of an in-memory mailbox before journaling. Investigate manually. Never create a
replacement to resolve uncertainty.

### Closing from a Sent copy by hand

A reply from the prospect after the reservation keeps the attempt open, and while it
is open that reply reaches no queue. After checking Sent, a person runs
`close-from-copy --outreach-id ID`. The host scans again and closes the attempt with
every check above except the last one: the copy must still be the only exact one, be
this prospect's alone, and the scan must end with an empty quarantine. Nothing else is
accepted as proof, and no receipt can be typed in. A missing, doubled or different copy
leaves the attempt open and the command says why. Run again on a closed send, it
changes nothing. The send counts from the time of its copy, so a reply that came later
waits for an answer, and a block recorded later stays.

For programmatic binding, pass a trusted Profile and FakeMailbox to MailBinding.
The alternative Gmail and SMTP constructors require external Secret references and
one IMAP reader per monitored address. Keep credentials outside profiles, ledgers and
model inputs. There is no live transport switch in these commands. Real mailbox
delivery and provider-specific reconciliation have not been tested by this rehearsal.
