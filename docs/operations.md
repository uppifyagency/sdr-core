# Daily operations and cycle integration

Use a private data directory per installation. The examples below only read local data.

```sh
sdr queue --profile profiles/corvino-labs --data-dir .sdr-demo
sdr queue --lane outreach --profile profiles/corvino-labs --data-dir .sdr-demo
sdr report --profile profiles/corvino-labs --data-dir .sdr-demo
sdr metrics --data-dir .sdr-demo
```

A fresh directory yields an unconfigured queue with zero send slots. Neither queue nor
report binds a profile. Reports contain private owner tasks. Only metrics exports aggregate
counts, durations and segment aliases. Small groups can still be identifying in context.

`responseMinutes` in the metrics counts working minutes of the adopted calendar: workdays
inside the send window, holidays excluded. A reply that waits over a weekend does not gain
two days. `pending` counts customer replies that still wait for an answer. Each of them
accrues until the moment of the readout. Without adopted rules there is no calendar, so no
reply is measured.

To count late replies, set `reply_target_minutes = 30` (or another positive integer)
under `[report]` in `profile.toml` and adopt the updated rules. This adds `target` and
`overTarget` to `responseMinutes`. Both answered and pending cases count when their
working time strictly exceeds the target, before rounding. Omit the field to keep
the existing profile digest and metrics shape.

## Read one lane

Use the full queue for scheduler input. Its `contactChecks` list matches
`sdr contact-checks`. Only an operator verifies these addresses, so they
stay outside lane views and never trigger a run.

A lane view keeps the same date, configuration,
limits, window and mailbox freshness. Rows keep their original order and contents.

- `--lane replies` includes replies, deal reminders and `uncertain`, the IDs of sends
  still sending or with unknown outcomes. Reconcile these before retrying.
- `--lane outreach` includes follow-ups, their history and pause flag, new contacts,
  labels and the next send time.
- `--lane research` includes research, prospecting blocks, demand, segments and
  `deferred`. Those counts and samples are context only.

Only the full queue has `stopped`, the number of prospects and sequences that each rule
keeps out of the lists.

Outreach and research see `repliesPending` instead of message and reminder rows.
An agent reply or a due reminder sets it. Owner and closed rows do not.
The flag is informational. Keep sending to the listed rows, because a prospect that
waits for our reply is never among them. In the replies lane, `holds` names the
prospects that each message holds.
If a required field is missing, stop and inspect the producer.

### Read the text behind a row

Rows carry no message text. Read it with `sdr read-message --message-id ID`, where `ID` is
the `id` of a reply row or the `replyTo` of a deal reminder.

`message` is what the customer wrote. `lastSent` is the latest accepted send to that same
person, on any thread. It is `null` when we never wrote to them, for example when a
colleague of the contact replies. It covers the sending mailbox only, so mail the owner
wrote from their own mailbox does not appear. The command fails with exit code 2 when the CRM does
not have one of the two texts, and names which one. It changes nothing. The output holds
private mail, so do not save it in logs.

## During a model usage pause

The heartbeat keeps `outcome.status` at `paused` and preserves `resumeAt`.
If enabled, the daily report runs first under the cycle lock. Automatic delivery can
access Sent and send the report once during the pause. The default operator mode
leaves it due. The five-second wait applies only to the local queue read.
The warning uses stored
data without syncing mail or reconciling sends. New mail will only appear after sync.
A top-level `warning` of `work_pending` calls for checking agent replies, reminders
and uncertain sends. `queue_unavailable` means the read failed or timed out.
A successful read with none of these tasks omits the warning. No model runs.

## What did the runs spend?

```sh
sdr usage --state-dir .sdr-demo
sdr usage --state-dir .sdr-demo --from 2026-12-01T00:00:00+01:00 --to 2026-12-08T00:00:00+01:00
```

Every run that reaches a lane appends a start row and a final row to `runs.jsonl` in the
state directory: run ID, lane, start, end, status, failure class, requested and effective
model, and token counts. The file holds no prompt, address or model text. A run that fails
to start keeps the lane it attempted and the status `failed`. A row still `running` after
its process ended marks a run that was cut short.

| Field | Meaning |
| --- | --- |
| `runs` | One row per run ID that started in `[from, to)`, oldest first. |
| `input`, `cached`, `output` | Tokens as reported. `input` includes `cached`. |
| `netInput` | `input` minus `cached`, only when both are known. |
| `total`, `lanes` | Sums of the known counters, overall and per lane. Rows without a valid lane form the `(unknown)` group. |
| `missing` | Runs per counter that reported nothing. A missing counter stays `null` and is never added as zero. |
| `anomalies` | Problems by line number or run ID: `unreadable`, `missingId`, `invalidStart`, `invalidField`, `invalidTokens`, `cachedOverInput`, `conflict`. |

Identical copies of a row count once. The start row and the final row of one run are its
normal history. Any other pair of different rows with one ID is a `conflict`: the concluded
row with more known fields wins, and the anomaly names both lines. The reader copies an
allowlist of fields and drops everything else, so appended or merged files cannot leak text.
Model and effort names must look like identifiers (letters, digits and `._:/[]-`, at most 64
characters). Anything else becomes `null` with an `invalidField` anomaly.

The ledger is written last. If the final row cannot be written, `sdr run` exits with an
error after the quota pause, the suspension and the heartbeat are already saved. If the
start row cannot be written, the run stops before it calls a model.

| Runtime | Tokens | Effective model | Effective effort |
| --- | --- | --- | --- |
| `claude` | From the JSON result. Cache reads and writes are added to `input`. | The model in the result, when exactly one served the call. | Not reported. |
| `codex` | From the `turn.completed` event of `codex exec --json`. | Not reported. | Not reported. |
| `fake` | None, so every counter is missing. | None. | None. |

A simulated delivery run that needs no model call records zero tokens, which is known.
The ledger does not count sends or handled replies. Read those from `sdr report`.

## Reserve model capacity for replies

After observing a reset, put `capacity.json` next to `runs.jsonl` in the private
state directory. Use your own dates, integer budget and nonnegative integer weights.
This example uses arbitrary local units. Only runs in this directory contribute.
The provider may also charge for activity elsewhere.

```json
{
  "observedReset": "2026-12-15T09:00:00+01:00",
  "until": "2026-12-15T14:00:00+01:00",
  "budget": 100000,
  "weights": {"input": 1, "cached": 0, "output": 2},
  "thresholds": {"normal": 50, "reduced": 30, "priority": 15}
}
```

Use a positive budget and at least one positive weight. Each concluded run starting
in the window contributes `netInput × input weight + cached × cached weight + output × output weight`,
including failed and blocked attempts. The optional thresholds above are the defaults.
They are strictly decreasing percentages from 100 down to 1. The scheduler chooses
the highest threshold met by the unspent share of the local budget.

| Outcome band | Eligible work after replies and reminders |
| --- | --- |
| `off` (file absent) or `normal` | Usual outreach and research |
| `reduced` | Outreach, plus research during minutes 00–09, 20–29 and 40–49 of the scheduler clock |
| `priority` | Due follow-ups with an available send slot |
| `replies` or `unknown` | None |

A `reserved` outcome defers work without starting a run. Regular send checks still
apply. The automatic owner report runs independently. A provider pause takes
precedence even if the file is removed. After a pause the observed reset must be
at least as recent as the provider resume time. The window includes the reset and
excludes `until`. It never rolls forward automatically.

Inspect `sdr usage` if the band is `unknown`. Check for a missing or empty ledger, anomalies,
open or future runs, a run crossing the reset, or missing counters in the window.
An invalid or expired configuration also gives this band. Correct the evidence or
replace the window after an observed reset. Removing the configuration disables
the reserve without changing provider state.

### Use two observed quota windows

A trusted host can replace the local estimate by writing `{"enabled":true}` to
`quota.json` in the private state directory. Keep this switch separate from the
sample. Only a missing switch file or `{"enabled":false}` selects the local
estimate. Keep both files under host control, outside model work directories.
The host must supply usage for the account serving this cycle. The scheduler
does no provider discovery.

Atomically replace `quota-sample.json` before the cycle. Use UTF-8 JSON, at most
8192 bytes per file, with exactly the fields shown. For a cycle at 10:00 UTC
a valid example is

```json
{
  "observedAt": "2026-12-15T10:00:00Z",
  "limitReached": false,
  "windows": [
    {"minutes": 300, "usedPercent": 60, "resetsAt": "2026-12-15T14:00:00Z"},
    {"minutes": 10080, "usedPercent": 67, "resetsAt": "2026-12-20T10:00:00Z"}
  ]
}
```

Supply each duration once, in either order. Usage is an integer from 0 to 100.
Times require offsets. The observation must be 0–60 seconds old inclusive and
at or after the last provider resume time. Both resets must still be ahead and
within one window duration of observation. A missing or invalid sample, or an
unreadable or malformed switch, gives `unknown` and reserves capacity for replies.

At least 40% must remain in the five-hour window and 33% in the weekly window
to admit outreach or research. A reached limit always selects `replies`.
At 50% or more in both windows the band is `normal`. Otherwise admitted work
uses `reduced` timing above with a five-minute research timeout. In this example
research can start at 10:00. Every retry starts a new cycle with a fresh read.

The heartbeat records validated admission data in `outcome.quota` as `observedAt`,
`shortRemaining`, `longRemaining` and `limitReached`. This field is absent without
a valid observation. Never use a heartbeat to authorize the next run.
The runtime has no cooperative checkpoint. There is no periodic guard or
quota-triggered termination. A quota change cannot interrupt a send.

## Trusted setup

The cycle owns the profile directory and clock. Keep credentials outside profile files.
Load the rules with `OperationsProfile.load(directory)` from `sdr_core.core.operations_profile`.
The typed company profile, dossier policy and segment registry are available as `profile`,
`dossier` and `registry` on the result.

```python
from sdr_core.core.codec import encode
from sdr_core.core.commands import Command
from sdr_core.core.model import CommandId
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.store import Store

rules = OperationsProfile.load(directory)
store = Store(data_dir)
snapshot = store.read()
command = Command(CommandId(change_id), "configure_operations", now, encode(rules))
store.execute(snapshot.revision, command)
```

Use a new change ID for each administrative change, including rollbacks. The versioned
document and SHA-256 digest are stored with the ledger. An actual change stops ready drafts.
Reconfiguration keeps accepted receipts and unresolved reservations. Changing mailboxes
also requires a new sync. Compare the current trusted rules with `snapshot.crm.operations`
before the cycle and again before dispatch. Stop on mismatch. The digest checks consistency,
it does not authenticate a caller. The older `configure_sending` cannot authorize a new send.

## One cycle

1. Only the trusted adapter supplies `ingest_message`, `begin_mailbox_sync`,
   `record_mailbox_sync` and `outcome`. Send `begin_mailbox_sync` with an empty payload
   before a scan. It clears the sync time, so an interrupted scan cannot leave an older
   one in force. Log the sync only after all messages have been ingested and no message
   is in [quarantine](delivery.md#mailbox-scans-and-quarantine). Use `Command.parse_untrusted`
   for HTTP or model input, with a narrower per-lane allowlist and a host-supplied timestamp.
   Never give a model access to the data directory, provider credentials or the admin path.
2. Call `build_queue(snapshot.crm, rules, now)` from `sdr_core.core.queue`. Pass the result
   to `choose_lane` or serialize `queue.as_json()`. The scheduler accepts that same
   `sdr-queue/1` document via `load_queue`. The outreach lane is called contacts in the skills.
   Replies run first, but they stop only their own prospects. If the replies lane stalls,
   the next lane with work runs. `prepare_step` and `reserve` refuse every step, to any
   contact, for a prospect with an open message or an answer without a confirmed result.
   An open message without a link holds the prospect with the sender's address. It also
   holds prospects already contacted at the sender's company. A website counts for all of
   them when they also have a mailbox on it. Any other website or mail domain counts only
   if a single contacted prospect uses it. Mail dated more than a day before our first
   send holds nobody by company. List webmail and shared website platforms in
   `caps.shared_domains`, so their mail holds nobody by domain.
   A refusal or an opt-out that a colleague sends outside the thread holds the prospect
   too, until a person reads it.
   No reminder goes out while a message that may be the answer is open.
   `resolve_non_commercial` takes messageId and evidence. It releases mail under review,
   unlinked messages, a colleague's refusal and the mail of a won customer. With
   `automatic: true` it also dismisses a linked reply that nobody wrote. The sequence then
   goes on, or the owner decides if there was already a conversation.
   A stop that may be our own quoted words also waits for review.
   `confirm_reply` does the opposite: it marks an unclear or unlinked message as a reply.
   It takes messageId, evidence and prospectId, which can be left out when the message is
   linked to one prospect. The conversation then follows the usual path. A message older
   than our last answer can only be dismissed.
   Review suppressions before answering.
   `deals.blocked` lists the reminders that are due but refused, with the code in `reason`
   and the sentence in `detail`. They are not work for the lane: a person closes the deal
   or removes the cause. A won deal stays won. New mail from that customer is an `owner`
   row until the owner writes back or someone dismisses it.
   `bouncedContacts` lists prospects whose addresses all failed. Replace the address with
   `edit_prospect` and the first contact opens again.
   `deferred` lists prospects that wait for a review instead of a date. Its counts per
   reason are complete, its sample is capped and moves each day, and it never creates
   lane work. First contacts wait as `excluded`, `research`, `monitor`, `requalify` or
   `experiment`. The last one means that a running experiment assigns them a variant it
   does not define. Declare a new experiment on that dimension to assign them again.
   Follow-ups wait as `review`, `timing`, `contact`, `requalify`, `failed_attempt` or
   `auto_reply`. A complete dossier recorded after the event lifts the last three. A failed
   attempt holds nothing once the same step is accepted for the same address with a later
   reservation. `toResearch` also offers held follow-ups, with the reason in `hold`, so a new
   check can lift the hold. `failed_attempt` and `auto_reply` are offered as soon as the list
   has room. `review`, `timing` and `contact` are offered when the dossier is missing or
   expired. They take at most half of the list, rounded up, and keep that half in the send
   window even when enough companies are ready and no new research is offered. The daily
   report counts `failed_attempt` and `auto_reply` holds until a new dossier lifts them. A dossier from the research lane has the time
   when its study began, so mail found during the study still needs a new check. Nothing is lifted by time alone, and `requalify` is not offered there.
   A level under `first_contact.with_source` waits as `monitor` until the dossier names,
   in `levelSources`, the page among its sources that shows it.
   With an `[occasion]` section in `dossier.toml`, a dossier names the day of the occasion in
   `occasionDate`: required for a level under `upcoming`, optional under `current`, refused
   for any other level and once the day has passed. Within `window_days` (90 by default) an
   occasion is current, so an `upcoming` level without its page in `levelSources` is refused.
   A fresh A or B dossier that waits as `monitor` at an `upcoming` level without that page
   enters `toResearch` once, with `resume` `occasion_near` and `occasionDate`, from the day the
   window opens, when the list has room. Saved without the day, it enters from the next day as
   `occasion_undated` and waits under that reason until then. These rows come first in their
   segment, the nearest occasion first. The new dossier ends them, because it names the day
   and a near occasion can no longer wait at an `upcoming` level.
   A fresh dossier that lacks only axes named in `first_contact.search_first` also enters
   `toResearch`, with those axes in `missing`. These rows come after held follow-ups and
   before new companies, highest score first. If a new dossier still lacks only those
   axes, the CRM parks the prospect for 30 days, so one search never repeats every day.
   Saving a correction to such a dossier counts as the search. Name there an axis that a
   second look can settle, such as who decides or photos that did not load.
   `goodWithoutFirstContact` counts by reason the fresh A or B dossiers that are not ready
   for a first contact. It uses the reasons of `deferred` and `stopped`, plus `search` for
   the targeted search, the `resume` reason of a company back for its occasion, and
   `new_study` for a dossier that must be done again. Deals are left out. The daily report
   shows it in one line. It creates no work.
   `stopped` counts the rest by reason, without IDs, under `firstContact` and `followUp`.
   Reasons include `parked`, `suppressed`, `owner`, `waiting_for_reply`, `closed_segment`,
   `in_flight`, `not_due`, `paused`, `no_thread` and the final status of a sequence.
   It creates no work. A held follow-up row for `auto_reply` names the message in
   `messageId`. A step sent late moves the next one, so two steps always keep the days
   that `step_days` puts between them. Prospects past the first contact are not under
   `firstContact`.
   Replies are never deferred. `historicalFollowUps` is internal review only. A trusted operator may adopt a verified
   earlier outbound with `resume_history` using prospectId, messageId and outreachId.
3. For each write use `Store.execute(snapshot.revision, command)`, then read a fresh snapshot.
   Reuse a command ID only for a retry of the same content. Re-evaluate the queue after
   revision conflicts. Research and market commands are `record_dossier` and
   `record_prospecting`. Check the queue's suggested region and segment.
4. Use a valid `preparedId` if present. Otherwise `prepare_step` takes outreachId, prospectId,
   to, step and body. Step 1 includes subject and labels. Pass outsideExperiment only with
   a reason. The last step repeats its closing sentence in farewell. For `prepare_reply`
   use outreachId, prospectId, messageId, to and body. Use the actual sender and latest
   message. A reminder targets its replyTo.
5. Reserve with outreachId, a unique attemptId and the stored contentHash. Dispatch only
   after a **new** transition from ready to sending for that attempt. Never dispatch on
   replay or on an existing attempt, even under a different command ID. Use the stored
   subject, rendered body, recipient and thread. Do not append a second footer.
6. Record outcome with outreachId, attemptId and outcome. Sent requires receipt fields
   providerId, acceptedAt and threadId for threaded sends. A receipt that names the thread
   of another prospect's mail is refused, and the error names both sends. Reconcile sending
   and unknown attempts against sent mail before any retry. Never create a replacement to
   resolve doubt.
   A report is read-only until `record_report` records the delivery receipt.

The offline conversation replays in `tests/test_statechart.py` exercise S1 through S11
with invented records and no provider. Run them with `PYTHONPATH=src python3 -m pytest -q
tests/test_statechart.py tests/test_queue.py`.

## Owner notes

The owner tells the agent what happened outside the mailbox by writing a note: an email
from the send mailbox to itself alone, with no Cc or Bcc. The copy in the Sent folder proves
that the agent's own mailbox wrote it. The CRM stores it as an owner note with its text
above any quoted or forwarded part, at most 2000 characters. A note links no prospect,
moves no deal and holds nobody. The same mail read only in the inbox, as a forged sender
would make it, is kept as an `invalid` note and can never act. Sent is scanned first, so
a note normally keeps its Sent reading and the inbox copy is skipped. When the owner
mailbox is the send mailbox, the daily report is self-mail too, so that profile has no
notes.

Unread notes come first in the replies lane, in `ownerNotes` with `id`, `at` and `text`,
oldest first. `notesToConfirm` counts the notes read since the last report. The agent
answers each note once with `apply_note`:

| Field | Meaning |
| --- | --- |
| `messageId` | The note. |
| `outcome` | `apply`, `ask`, `refuse` or `request`. |
| `understood` | What the agent understood, 1 to 1000 characters. Always required. |
| `question` | Required for `ask`. |
| `wontDo` | Required for `refuse`: one phrase for each thing the agent will not do. |
| `quote` | For `apply` and `request`: words of the note that name the prospect. |
| `prospectId` | Optional. It must be the prospect the quote names. |
| `commands` | For `apply`: `park` or `update_deal`, each `{"type", "payload"}` without a prospect or command ID. |
| `dateQuote` | Words of the note that give the date of `until` or `resumeOn`. |

The quote must be whole words of the note, compared without case or accents. Every word of
it longer than two letters must appear in the name, website host or contact addresses of
exactly one prospect. A prospect parked as the duplicate of another that the quote also
names does not count, until it has been worked. Two companies with one name are refused:
use `ask`. If another prospect named in full in the note shares a word, quote the words
that tell them apart.

The CRM writes the evidence of every command: "Owner note of DATE: understood". A
`qualify` transition, qualification facts and requests are refused, since they need the
prospect's own words. Anything else is refused too: put it in `wontDo`. If the prospect
wrote after the note and nobody answered, `apply` is refused until the agent answers.

A command date needs `dateQuote`. The note must contain exactly one date the CRM can read,
the quote must cover it and every command date must equal it. Relative words count from the
note's local day. ISO dates such as `2027-01-15` and day/month dates such as `15/01`,
`15/01/2027` or `15/01/27` work in any language. In English and Italian the CRM also reads a
day with a month name or an abbreviation of three letters or more, an English month before
its day, today, tomorrow, the day after tomorrow and weekdays, which always mean the next
one and never today. A bare number is a day only after a word such as `il`, `l'`, `dal`,
`entro`, `on`, `by` or `the`, or after a weekday. A time, an amount or a number before
another word is not a date. "Today" beside another date says when they spoke and does not
count. In any other language, write numeric dates or let the agent ask.

A note never releases a suppressed contact. With a blocked contact, `nurture` and
`hand_back` are refused, while `park` and closing moves still run. `request` is valid only
for a prospect with a blocked contact: it records the address and reason for the owner and
changes nothing else.

The daily report lists the unread notes with the oldest date, and every note read since the
last report with its date, outcome, prospect, what the agent understood, question, refusals
and blocked contacts. Invalid notes are listed too, so the owner learns they did not count.
The host saves the listed IDs in `reports/DATE.notes.json` before the report text. After
`record_report` it runs `confirm_notes` with the report receipt for exactly those IDs. A
note read after the text was written waits for the next report. `confirm_notes` belongs to
the host and is refused from a model.

## Decision evidence and internal reviews

To require evidence across an adopted profile, add a table like this to
`dossier.toml` and adopt the new snapshot. Choose names and levels from your own policy.

```toml
[decision_evidence]
reviews_per_day = 60

[decision_evidence.checks]
authority = { access = ["decision_maker"] }
occasion = { timing = ["now", "later"] }
```

Define 2 to 30 checks. For each one, supply a fact under the matching key in
`record_dossier.evidence`. A fact contains a distinct `query` (8–600 characters)
naming the company or its site domain, a distinct `finding` (20–2000 characters),
a `source` URL from the research and a boolean `confirmed`. Use the original page.
A match on any axis and level listed for the check requires confirmation. An empty
table requires a fact while allowing either confirmation value. The CRM validates
the submitted data locally. The researcher must read and verify the source.

The research lane receives up to five internal tasks in `toReview` during the
send window. `reviewCount` includes the whole eligible backlog, even outside the
window. The daily limit (1–1000, default 60) counts every accepted review version
on the profile's local date, independently of dossier work. Only complete tier C
records missing valid evidence enter this backlog. For an internal review use
`review_dossier` with these fields from the row and your findings.

- Copy `prospectId`, `name`, `dossierAt` and `previousVersion` exactly.
- Supply `facts` with the same keys and format as evidence. These public sources
  may be new. Give a distinct `nextAction` of 10–4000 characters.
- Choose `opportunity` to request full research or `revisit` or `exclude` to
  defer it for `max_age_days` from the review. All three require a new dossier
  before first contact. The queue marks that work with `fullReview`.

For a correction read the latest snapshot. Use the number of entries in the
prospect's `dossierReviews` as the previous version, including older dossiers.
Retry an unchanged command with its original command ID. A date parking allows
internal review but delays full research until expiry. A requalification hold,
a suppression, a conversation stop or owner control prevents internal review.
A review leaves the dossier, stage, parking and send permissions unchanged.

### Bounded research in delivery

Enabling observed quota also enables research proposals in the delivery cycle.
Use a read-only runtime with no CRM or mail credentials. The host checks a fresh
sample before each write, so continue publishing samples during model calls.
A missing or stale sample stops further writes. The heartbeat is diagnostic only.

After the quota and scheduling gates admit research, the smaller remaining
percentage sets the batch size. At 70 or above the limit is four companies,
at 50 through 69 it is two, and in the reduced band it is one. Reduced turns
expire after five minutes and normal turns after twenty. The host also stops
at a local date change, suspension, closed window or stale mailbox. An uncertain send,
an open reply or a reminder keeps only its own prospect out of the batch. The host checks
the current CRM between writes and drops a company that writes during the turn.
An incoming message must have reached the CRM for this check to see it.

One turn covers one category. The cursor in the private state directory rotates
through internal reviews, [finished source requests](adapters.md#resumable-source-reviews),
dossiers and classifications. It advances on assignment, including when a model
omits a company. The usual stall guard still applies. The snapshot runner only
offers read-only assignments and has no access to the source review files.

The model returns one JSON object keyed by assigned ID. An omitted ID stays
pending. A CRM value has a type and payload. The host supplies the prospect ID,
command ID and time. Only these actions are available.

| Queue | Actions |
| --- | --- |
| toReview | review_dossier with the current version and dossier time |
| toResearch, including held follow-ups with `hold` and targeted searches with `missing` | record_dossier or park with a reason. Before the first contact, `parkReason` in the dossier does both in one command, for 30 days, until the occasion window opens if sooner, or until the end of a longer pause |
| toClassify | classify_prospect with an open segment and evidence, or park with a reason |

Classification covers unsegmented source records in a country served by an open
segment. It leaves contacts unchanged. The ordinary queue and command rules
still apply. Each accepted CRM command stands if a later command fails. A blocked
turn can therefore have saved work. Check the current queue before retrying.
