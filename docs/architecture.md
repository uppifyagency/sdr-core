# Why a draft needs a reservation

A reply can arrive between drafting a message and sending it. A process can
also crash after a provider accepts mail. These two gaps explain why the CRM
tracks the draft, the attempt and the receipt separately.

## Who can change the CRM?

| Input | Responsibility | Boundary |
| --- | --- | --- |
| Company profile | Defines the calendar, limits, content rules, dossier and segments | A trusted local operator adopts a versioned snapshot of the rules. |
| Mail and site adapters | Turn incoming events into records | The host supplies trusted evidence. Message text remains untrusted. |
| Prospect source | Collects candidate companies outside the CRM | Every field is untrusted. The CRM screens each lot and only an admitted candidate becomes a prospect. |
| Queue and lanes | Derive work from the current revision, rules and clock | A lane may propose an action. Its queue can go stale. |
| Command handler and store | Check transitions and persist accepted changes | Writers supply the revision they read and a command ID for retries. |
| Outbound adapter | Submits the stored message and returns evidence | The caller must distinguish a new reservation from a replay. |

The HTTP API and a model can request a subset of commands. The host parses
untrusted input and narrows the allowed commands for each task. Administrative
configuration and provider evidence stay with the host. A digest lets it
compare the current files with the adopted rules. Anyone can compute a digest,
so the host still needs to control who can change the files.

## What happens when state changes?

1. **Prepare.** The CRM checks the proposed content and stores the rendered
   message, including its footer. The content hash identifies what was approved.
2. **Reserve.** The caller supplies that hash and a fresh attempt ID. The CRM
   checks eligibility again. If another writer recorded an opt-out, a stale
   revision requires a fresh read and the suppression prevents a new send.
3. **Dispatch.** Only the caller that obtained a new transition from ready to
   sending may hand the stored message to the adapter. Replaying a successful
   command can reproduce its result without granting another send.
4. **Record the outcome.** A receipt ties acceptance to an attempt. If the
   process stopped after dispatch, the CRM may still show an attempt in
   progress. Reconcile it against sent mail before deciding how to proceed.

Replaying the ledger reconstructs local decisions from recorded inputs,
including earlier versions of the rules. It cannot tell you what happened
inside a remote mailbox. That distinction matters when switching adapters or
recovering from an interruption.

See [daily operations](operations.md) for the command fields and
[the tutorial](tutorial.md) for a queue you can inspect without credentials.

### Optional extra web searches

To opt in, add this table under the profile's existing `[web_search]` with
a language. Use names from the profile's markets. This example uses the
fictional sample profile.

```toml
[web_search.extra]
markets = ["italy", "europe"]
min_remaining = 50
daily_target = 7
empty_limit = 2
```

Only the market list is required. The delivery host handles scheduled
collection and review first, then accounts without a dossier, then A/B
refreshes. When the queue needs prospects, extra web work precedes other
dossiers. Replies and outreach retain their normal precedence. Without the
table, existing batch rotation and web preferences still apply.

Both observed quota windows must have at least the configured percentage
left (50–100). An estimate cannot authorize an extra. The CRM records the
attempt before the web call, including both remaining percentages and reset
times. An interrupted attempt counts as empty. A completed review fills in
the same block, even for zero admissions. Reviews must finish the same local
day. The daily target counts all companies created that day, including
manual additions. If space shrinks during review, the host admits approved
candidates in collection order and counts overflow as `daily_limit`.
The empty streak counts only consecutive extra attempts.
Neither stop prevents scheduled work.

Markets rotate in list order, skipping markets without an eligible segment
or unused region. The scheduled region stays reserved even before its time
slot. A manual override cannot reuse an extra region.

To pause Ghost Map collection, pending reviews and dossier work together,
set `ghost-map.json` in the private store to `{"enabled":false,"areas":[]}`,
keeping the original areas in the array for later use. Set `enabled` to
true to resume. The original array format remains enabled. Disabling the
source preserves existing files and CRM records.
