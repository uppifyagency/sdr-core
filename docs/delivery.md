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
| `ingest` | Scan the simulated sender's Sent folder and all monitored inboxes. Only a complete scan certifies freshness. |
| `queue` | Show eligible targets and existing prepared IDs using the current host clock. |
| `prepare --payload JSON` | Apply a local prepare_step payload. Add `--reply` for prepare_reply. See [field definitions](operations.md). |
| `reserve --outreach-id ID` | Recheck the queue, reserve and dispatch one ready draft to FakeMailbox, then record its outcome. |
| `outcome --outreach-id ID` | Reconcile local acceptance evidence. It takes no user-supplied receipt or status. |
| `cycle` | Sync, reconcile and run at most one lane, using a local prepared draft or the fixed example briefs for steps 1–3. Research, reports and other missing drafts stop for operator work. |

The manual commands never seed prospects. Use the existing CRM commands to add a
fictional prospect and dossier. For inbound simulations, inject messages into a shared
FakeMailbox with its Python `deliver` method before calling `Delivery.cycle`. Each new
CLI process starts with empty folders. The snapshot-only scheduler command `run` does
not dispatch mail.

## Recovery and trust

The host supplies the recipient, step, command ID, clock and attempt ID. Only the
outreach lane may request model copy for prepare_step. The CRM renders and hashes the
message. A replay, an open attempt or a stale revision never authorizes delivery.
The writer lock covers the final authorization check, transport and receipt save.
Provider latency therefore delays other writers. The model runs outside this lock.

Keep `state.json`, backups and `receipts.sqlite3` together in the private directory.
After a crash run the cycle again. A journaled receipt can complete a pending outcome.
A unique, matching Sent copy also needs confirmation from the adapter. Missing evidence
leaves the attempt unknown, including loss of an in-memory mailbox before journaling.
Investigate manually. Never create a replacement to resolve uncertainty.

For programmatic binding, pass a trusted Profile and FakeMailbox to MailBinding.
The alternative Gmail and SMTP constructors require external Secret references and
one IMAP reader per monitored address. Keep credentials outside profiles, ledgers and
model inputs. There is no live transport switch in these commands. Real mailbox
delivery and provider-specific reconciliation have not been tested by this rehearsal.
