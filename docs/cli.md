# CLI reference

Install the package in an active Python 3.11+ environment. The examples
assume the checkout root and new, disposable directories. Run them in order.
Paths are relative to the current working directory. Keep private profiles,
credentials and operational data outside the checkout.

```sh
sdr --version
sdr --help
```

Use `--help` after a command or subcommand to inspect its options.

## Verification

| Invocation | Scope |
| --- | --- |
| `verify` | Check required paths, privacy and skills at the Git root, falling back to the working directory. |
| `verify --root DIR` | Check the specified repository. |
| `verify --profile PATH` | Validate a directory or profile TOML file, segment definitions and dossier rules. No repository discovery or privacy scan. |
| `verify --root DIR --profile PATH` | Run both checks. |

Success prints `sdr verify: ok` and exits 0. Findings exit 1. A profile
check does not bind rules to the CRM or check provider access.

## Delivery simulation

Every command in this table requires `--data-dir DIR --profile DIR`. Only
`demo` and `configure` initialize an empty directory. Give each its **own**
directory. The demo fixes the clock and seeds fictional records. The manual
simulation uses the host clock and starts without prospects.

| Command and extra arguments | Effect |
| --- | --- |
| `demo [--runtime fake\|codex]` | Rehearse the fictional first contact. The default draft is offline. The optional Codex runtime requires Git, file symlinks and an authenticated CLI and consumes remote quota. |
| `configure` | Adopt the trusted rules or update them. Changed rules invalidate ready drafts. |
| `ingest` | Scan simulated folders. Record freshness only after a complete scan with an empty [quarantine](delivery.md#mailbox-scans-and-quarantine). Lists where each held message is. |
| `release --mailbox M --folder F --uid-validity V --uid U --reason TEXT` | Release one held message after reading it in the mailbox. The ledger keeps the reason. See [releasing a hold](delivery.md#releasing-a-hold). |
| `close-set-aside --message-id ID --evidence TEXT` | Close the review of a [message set aside](delivery.md#messages-set-aside) after reading it in the mailbox. Record a stop first. |
| `prepare --payload JSON [--reply]` | Store a sequence step or reply using the [payload fields](operations.md). |
| `reserve --outreach-id ID` | Check eligibility, reserve and dispatch a ready draft to fake mail, then record the result. |
| `outcome --outreach-id ID` | Reconcile local evidence for an attempt. No receipt argument is accepted. |
| `close-from-copy --outreach-id ID` | Close an uncertain send from its exact Sent copy after checking it, despite later mail. See [closing from a Sent copy by hand](delivery.md#closing-from-a-sent-copy-by-hand). |
| `cycle` | Sync, reconcile and run at most one lane. Missing drafts or research can require operator work. |

```sh
sdr configure --data-dir .sdr-practice --profile profiles/corvino-labs
sdr activate --state-dir .sdr-practice
sdr ingest --data-dir .sdr-practice --profile profiles/corvino-labs
sdr cycle --data-dir .sdr-practice --profile profiles/corvino-labs
sdr suspend --state-dir .sdr-practice
```

These commands use a new in-memory mailbox per process. State and receipts
persist on disk. A successful process exit does not prove a send. Check the
JSON status for pauses, suspension or pending work. See [delivery](delivery.md)
for recovery and [adapters](adapters.md) for programmatic provider access.

## CRM reads and changes

These commands default to `--data-dir ~/.sdr` and, except for `metrics`,
`--profile DATA_DIR/profile`. A configured CRM requires matching rules.

| Command | Result or required payload |
| --- | --- |
| `queue [--lane LANE]` | Full JSON snapshot by default. Choose `replies`, `outreach` or `research` for one view. Missing required fields fail the command. |
| `report` | Private daily report. Reading it does not mark it delivered. |
| `metrics` | Aggregate metrics without a profile argument. |
| `experiment` | Experiment ID, dimension and variants. |
| `park` | Prospect ID, reason and optional end date. `requalify: true` also asks for a complete dossier recorded after the parking before any step. `duplicateOf` names the prospect that is the same company: the duplicate waits 365 days unless you give a date. |
| `park-batch` | A `parks` array applied atomically. |
| `update-deal` | Prospect ID and deal transition. `hand_back` returns a conversation from the owner to the agent and ends the hold of the owner's earlier mail. |
| `resolve-non-commercial` | Message ID and evidence for dismissing unrelated mail. `automatic: true` also dismisses a reply that nobody wrote. |
| `confirm-reply` | Message ID and evidence that an unclear message is a reply. Add `prospectId` when no single prospect is linked. |
| `apply-note` | Message ID of an owner note, `outcome` (`apply`, `ask`, `refuse` or `request`) and `understood`. See [owner notes](operations.md#owner-notes). |
| `record-report` | Receipt for a delivered report. |
| `close-contact-check` | Check ID and outcome: `recovered`, `unreachable` or `excluded`. |
| `contact-checks` | JSON list of companies whose contact address still needs a manual check. |
| `read-message --message-id ID` | JSON text of one customer message and of our last send to the same person. Pass the `id` of a reply row, the `replyTo` of a reminder or the `offerMessageId` of an offer follow-up, which names the owner's offer. |

The nine writes from `experiment` through `close-contact-check` require configured
rules, `--command-id ID` and `--payload JSON` (one JSON object). Use a new
ID for each change. See [daily operations](operations.md) for retry rules.

## Lane control and scheduling

`activate` and `suspend` take `--state-dir DIR` (default `~/.sdr`). Use the
same directory as the manual simulation. Activation respects quota pauses.
Suspension prevents future runs and cannot interrupt a running task.
During a usage pause, check the top-level `warning` in `STATE_DIR/heartbeat.json`
for pending work or a failed queue read. See [daily operations](operations.md).

`run` selects at most one lane from a snapshot without dispatching mail.
It accepts `--state-dir DIR`, `--queue FILE` (default `STATE_DIR/queue.json`)
and `--profile DIR` (default `STATE_DIR/profile`). The default runtime is
`fake`. Choosing `--runtime codex` or `--runtime claude` requires `--model NAME`
and a separately installed, authenticated runtime.

`usage` reads the run ledger of one state directory and prints JSON. Each
run that reached a lane appends rows to `STATE_DIR/runs.jsonl`. `--from` and
`--to` select runs that started in that half-open interval. Both need a UTC
offset. Omit one to leave that side open.

```sh
sdr usage --state-dir .sdr-practice
sdr usage --state-dir .sdr-practice --from 2026-01-01T00:00:00+01:00 --to 2027-01-01T00:00:00+01:00
```

See [daily operations](operations.md#what-did-the-runs-spend) for the fields.

`schedule install` takes `--every INTERVAL -- COMMAND ARGS...`, for example
an interval of `30m`. Use the same `--name`, `--state-dir` and `--backend`
for `status` and `uninstall`. The default backend `auto` selects the system
scheduler. The following example only saves and removes a fake job.

```sh
sdr schedule install --backend fake --state-dir .sdr-jobs --every 30m -- sdr --version
sdr schedule status --backend fake --state-dir .sdr-jobs
sdr schedule uninstall --backend fake --state-dir .sdr-jobs
```

## Local server and offline benchmark

- `serve --data-dir DIR [--port PORT]` serves the CRM and HTTP API on
  `127.0.0.1` (default port 8765). It needs the writer lease. Stop the
  server before running another writer against the same directory.
- `bench pairs` prepares a blind ballot. `bench m1` scores a complete
  ballot of at least five pairs. `bench measure` compares at least three
  runs per version. `bench signature` describes the structure of one draft.
  See [benchmark inputs and commands](../bench/README.md).
