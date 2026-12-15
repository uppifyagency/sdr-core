# Daily operations and cycle integration

Use a private data directory per installation. The examples below only read local data.

```sh
sdr queue --profile profiles/corvino-labs --data-dir .sdr-demo
sdr report --profile profiles/corvino-labs --data-dir .sdr-demo
sdr metrics --data-dir .sdr-demo
```

A fresh directory yields an unconfigured queue with zero send slots. Neither queue nor
report binds a profile. Reports contain private owner tasks. Only metrics exports aggregate
counts, durations and segment aliases. Small groups can still be identifying in context.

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

1. Only the trusted adapter supplies `ingest_message`, `record_mailbox_sync` and `outcome`.
   Log the sync only after all messages have been ingested. Use `Command.parse_untrusted`
   for HTTP or model input, with a narrower per-lane allowlist and a host-supplied timestamp.
   Never give a model access to the data directory, provider credentials or the admin path.
2. Call `build_queue(snapshot.crm, rules, now)` from `sdr_core.core.queue`. Pass the result
   to `choose_lane` or serialize `queue.as_json()`. The scheduler accepts that same
   `sdr-queue/1` document via `load_queue`. The outreach lane is called contacts in the skills.
   Only `agent` replies block outreach. Review suppressions before answering.
   `deferred` lists prospects that wait for a review instead of a date. Its counts per
   reason are complete, its sample is capped and moves each day, and it never creates
   lane work. First contacts wait as `excluded`, `research`, `monitor` or `requalify`.
   Follow-ups wait as `review`, `timing`, `contact`, `requalify`, `failed_attempt` or
   `auto_reply`. A complete dossier recorded after the event lifts the last three.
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
   providerId, acceptedAt and threadId for threaded sends. Reconcile sending and unknown
   attempts against sent mail before any retry. Never create a replacement to resolve doubt.
   A report is read-only until `record_report` records the delivery receipt.

The offline conversation replays in `tests/test_statechart.py` exercise S1 through S11
with invented records and no provider. Run them with `PYTHONPATH=src python3 -m pytest -q
tests/test_statechart.py tests/test_queue.py`.
