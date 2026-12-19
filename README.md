# ![sdr-core](assets/logo.svg)

<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="assets/features/cover.svg">
  <img src="assets/static/cover.svg" alt="SDR Core with Ghost Map 2. Open-source Python software for B2B sales agents." width="100%">
</picture>

**Find companies, check their websites and follow up in the same conversation.**
SDR Core runs the sales queue in Python. Ghost Map 2 searches the areas you choose.
The CRM checks each proposed send against the latest replies, opt-outs and limits.

[Quickstart](#quickstart) · [Ghost Map 2](#ghost-map-2) · [Offline demo](#rehearse-a-delivery-offline) · [Architecture](#architecture)

<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="assets/features/workflow.svg">
  <img src="assets/static/workflow.svg" alt="Research the company, draft from evidence, enforce sending rules and prioritize replies." width="100%">
</picture>

## Ghost Map 2

<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="assets/features/ghost-map.svg">
  <img src="assets/static/ghost-map.svg" alt="An area search finds companies inside the radius. Selected sites are checked before CRM review." width="100%">
</picture>

When a market is due, the research lane runs [Ghost Map 2](https://github.com/uppifyagency/ghost-map-2)
in isolated Chromium. It checks the CRM before visiting sites and sends candidates to
review. A listing alone never triggers an email. A partial batch can yield qualified
companies while the market stays open.

From a checkout with a Python virtual environment, install and test the worker:

```text
python -m pip install '.[ghost]'
python -m playwright install chromium
sdr ghost --setup --data-dir .venv/ghost-check
```

The check uses a synthetic website in a temporary browser profile. It needs no
mailbox, API key or model. [Connect your search areas to a delivery host](docs/ghost-map.md)
for automatic collection, or [review a places export](docs/decisions/port-recovery.md).

## How sending works

A restaurant asks to stop while a follow-up is waiting. The CRM records the opt-out
and refuses the send even if the agent still has the old draft.

<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="assets/features/rules-in-code.svg">
  <img src="assets/static/rules-in-code.svg" alt="Of four proposed emails, only one gets a reservation. The others miss the sending window, target a blocked address or exceed the daily cap.">
</picture>

## Quickstart

Inspect the queue for [Corvino Labs](profiles/corvino-labs/context.md), a fictional
acoustic design studio. Start in the root of a fresh clone with Python 3.11 or
later, venv, pip and a POSIX shell. The base install has no runtime dependencies
(on Windows it adds `tzdata` for time zones).
Installation may download build tools.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install . >&2
sdr queue --profile profiles/corvino-labs --data-dir .venv/first-queue
```

**Expect an unconfigured queue and zero sends.** Look for `restaurants` and
`workspaces` in the JSON under `segments`. They show that the profile loaded.
The command reads the profile without binding it to the CRM, so `configured` is
`false`. There are no available sends (`sendableNow: 0`), even if the daily
budget shows capacity remaining. On a workday `hasWork` can be `true`, because
market prospecting is due.

This example needs no credentials, mailbox or model. The data directory is
disposable. Keep real CRM data private and outside the checkout.

## Rehearse a delivery offline

Keep the virtual environment active and use a **new** `.sdr-demo` directory.
Run the same command twice from the repository root.

```sh
sdr demo --data-dir .sdr-demo --profile profiles/corvino-labs
sdr demo --data-dir .sdr-demo --profile profiles/corvino-labs
```

The first run sends one fictional message to an in-memory `FakeMailbox`
(`dispatched: 1`). The second finds the saved receipt (`dispatched: 0`).
Both return `sentCount: 1` and the same `threadId`. The demo uses a fixed
clock and a built-in draft. It needs no credentials or model. Keep its saved
state separate from other simulations. For a fresh start, use a new directory.

See the [queue tutorial](docs/tutorial.md), [CLI reference](docs/cli.md),
[adapter guide](docs/adapters.md) and [architecture](docs/architecture.md).

## Architecture

1. **The owner sets policy.** A [company profile](profiles/corvino-labs) defines
   facts, voice, target segments and sending rules. A trusted administrator
   binds a version of those rules to the CRM.
2. **The agent proposes work.** The [queue](src/sdr_core/core/queue.py) describes
   one snapshot. The host limits which commands the agent can submit and keeps
   credentials and direct access to the store out of its reach.
3. **The core checks each change.** The [store](src/sdr_core/core/store.py)
   checks revisions. Preparing a draft and reserving a send are separate steps,
   so the system can check the current rules again before dispatch.
4. **The host handles delivery.** Dispatch through a [mail adapter](src/sdr_core/adapters/mail)
   only on a new reservation. Record the provider receipt. If the result is
   uncertain, check sent mail before retrying.

This is a work in progress. Read the [integration guide](docs/operations.md)
before connecting a provider. The [delivery CLI](docs/delivery.md) uses fake mail.
Gmail and SMTP are available through the Python API.

**Sender responsibility.** You decide whether you may contact each recipient.
Check the rules that apply in each market, review consent and data handling,
and make sure people can opt out. Review ambiguous replies yourself. Automated
checks alone cannot establish compliance.

## A day at Corvino Labs

These examples illustrate policy decisions. The timing and limits shown are
examples for a particular setup.

### Pick the next task

Handle replies that need the agent before starting outreach. An open reply holds
only its own prospect, so the others still hear from you. Research can fill a
quiet period. The owner can pause new runs.

<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="assets/features/lanes.svg">
  <img src="assets/static/lanes.svg" alt="Each run picks one lane in priority order, replies, outreach or research. A paused run starts none.">
</picture>

### Decide which rooms are a fit

Corvino scores five signals, including visible rooms and evidence of an acoustic
problem. Under its [scoring rules](profiles/corvino-labs/dossier.toml), a restaurant
with no room photos drops to tier C regardless of its total.

<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="assets/features/research-dossier.svg">
  <img src="assets/static/research-dossier.svg" alt="A score of eight out of ten lands in tier A. Only tiers A and B pass the research gate.">
</picture>

### Keep follow-ups in context

A restaurant can read the original proposal and both reminders in one thread.
The final message tells the reader the sequence ends there.

<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="assets/features/sequence.svg">
  <img src="assets/static/sequence.svg" alt="Three steps share a thread on days 0, 4 and 11. The third is the last contact.">
</picture>

### Space out sends

A daily allowance can grow over time. A separate burst limit makes a fifth
message wait even when the daily allowance has room.

<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="assets/features/send-caps.svg">
  <img src="assets/static/send-caps.svg" alt="The daily cap rises from 15 to 40. Four reservations in ten minutes delay the fifth until 10:10.">
</picture>

### Act on a refusal

When the CRM records a removal request, it suppresses the address, stops
pending steps and closes the open deal as lost.

<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="assets/features/opt-out.svg">
  <img src="assets/static/opt-out.svg" alt="A later draft for the same address is blocked after the recipient asks to be removed.">
</picture>

### Track an interested prospect

A request for a quote belongs with the owner. Track the offer and the next
reminder. If the conversation goes quiet, the deal can move into nurture.

<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="assets/features/deal-states.svg">
  <img src="assets/static/deal-states.svg" alt="After reminders at three and eight working days, the deal enters nurture for 90 days. A new message returns it to discovery. After two returns without an answer, it closes as lost.">
</picture>

### Compare drafts offline

Use the [blind benchmark](bench/README.md) to compare saved drafts for the same
prospect. A reviewer sees only the subject and body before choosing. The
benchmark neither calls a model nor sends mail.

<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="assets/features/blind-bench.svg">
  <img src="assets/static/blind-bench.svg" alt="Two drafts appear in random order as A and B. The key reveals their origins after the vote.">
</picture>

## Development

Install development tools with `python -m pip install -e '.[dev]'`. Run
`pytest -q`, `ruff check .`, `ruff format --check .` and `sdr verify` before
pushing. The last command checks the repository layout and privacy rules.
For staged privacy checks, install pre-commit and run `pre-commit install`.

[MIT license](LICENSE) · [Skill attributions](src/sdr_core/skills/ATTRIBUTIONS.md)
