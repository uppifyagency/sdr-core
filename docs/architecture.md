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
