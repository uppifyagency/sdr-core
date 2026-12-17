# How to connect an adapter

Start with the adapter that owns the effect you need. Run each Python block
independently with the package installed. The examples use memory or a temporary
directory. They contact no provider and install no system job.

## Choose the integration boundary

The [delivery CLI](delivery.md) always creates a fresh `FakeMailbox` per
process. To simulate a reply across cycles in Python, keep a single instance,
pass it to `MailBinding(profile, mailbox)` and inject incoming mail with
`mailbox.deliver` before the next cycle. Use a trusted, parsed `Profile`.

For a provider integration, construct [MailBinding](../src/sdr_core/delivery/binding.py)
with the profile, a Gmail or SMTP configuration and one IMAP configuration
for **each** sender and read-only mailbox. The owner address alone does not
require a reader. Match the SMTP username to the sender. Gmail accepts the
sender or `me`. `MailBinding.recovered` rebuilds a lost receipt from a Sent
copy. Gmail needs the thread ID that its IMAP server adds to each message. SMTP
needs the copy under the Message-ID we sent. Other copies prove nothing. Keep the
receipt journal. The scan closes an attempt only under the conditions in
[recovery and trust](delivery.md#recovery-and-trust). The examples below exercise only the fake adapters.

## Read a mailbox one page at a time

Keep one cursor per mailbox and folder. Start with `None`, ingest the messages,
then persist `next_cursor`. Continue while `has_more` is true. Saving the cursor
before ingestion can lose messages after a crash. The delivery scan follows this
rule and stores its cursors in the receipt journal. See
[mailbox scans](delivery.md#mailbox-scans-and-quarantine).

```python
from sdr_core.adapters.mail.base import MailboxId
from sdr_core.adapters.mail.fake import FakeMailbox

mail = FakeMailbox()
account = MailboxId("desk@corvino.example")
mail.deliver(account, "INBOX", sender=("buyer@shop.test",), body="Can we talk?")
page = mail.fetch(account, "INBOX", None, limit=10)
assert [message.body for message in page.messages] == ["Can we talk?"]
assert not mail.fetch(account, "INBOX", page.next_cursor, limit=10).messages
```

For IMAP, pass an `ImapConfig` with `host`, `username` and `password` to
`ImapReadOnlySource` in [imap_readonly.py](../src/sdr_core/adapters/mail/imap_readonly.py).
Use a lowercase mailbox address and a `Secret` from the mail base module that
references exactly one environment variable or private file. The source opens
folders read-only and leaves flags unchanged. On `UidValidityChanged`, stop
using that cursor and reconcile the folder before advancing it again.

## Check a sender and choose a transport

Use the fake to check receipt handling. It remembers Message-IDs for the life
of the instance. This example tests the adapter in isolation.

```python
from sdr_core.adapters.mail.base import MailboxId, MessageId, PreparedMessage
from sdr_core.adapters.mail.fake import FakeMailbox

mail = FakeMailbox()
message = PreparedMessage(
    sender=MailboxId("desk@corvino.example"),
    to="buyer@shop.test",
    subject="Sample request",
    body="Which size would you like?",
    message_id=MessageId("<sample-1@corvino.example>"),
)
receipt = mail.send(message)
assert mail.send(message) == receipt
assert len(mail.sent) == 1
```

In an integration, send only the CRM-rendered message for a fresh reservation.
Record the receipt as an outcome. For follow-ups, build
`ThreadRef.after(first_receipt)` from the first accepted message. A process
restart can erase the sender's cache. Reconcile uncertain outcomes before
considering another attempt. See [daily operations](operations.md).

- For [Gmail](../src/sdr_core/adapters/mail/gmail_api.py), give `GmailApiSender`
  a `GmailConfig` whose `credentials` reference a token or authorized-user JSON
  through `Secret`. Request `gmail.send` and `gmail.metadata` so the sender can
  read back the Message-ID if Gmail replaces it.
- For [SMTP](../src/sdr_core/adapters/mail/smtp.py), give `SmtpSender` an
  `SmtpConfig` with host, port, `starttls` or `ssl`, username and a password
  reference. The server's final reply to DATA confirms acceptance. Delivery
  can still fail later.

## Test a model response without launching a model

Inject a `FakeRuntime` with the response to exercise. Check both exit status
and the blocked flag before accepting output.

```python
from datetime import timedelta
from pathlib import Path
from sdr_core.adapters.runtime import FakeRuntime, RunResult

runtime = FakeRuntime(RunResult(0, stdout="BLOCKED missing evidence"))
result = runtime.run("Review the sample", Path.cwd(), timedelta(seconds=5))
assert result.returncode == 0 and result.blocked
assert len(runtime.calls) == 1
```

The [runtime package](../src/sdr_core/adapters/runtime/) also exports
`CodexExec` and `ClaudeCLI`. Supply an explicit model to the constructor.
Use a dedicated working directory without CRM data, a bounded timeout and
only the input needed for the task. On failure, pass `result.diagnostics`
to `classify_failure`. For a usage limit, call `resume_at` with the diagnostics
and current time. Treat an unknown reset time as unresolved. Validate any
proposed command against the lane's allowlist before applying it.

A result also carries `usage` (input, cached and output tokens) and the
`model` and `effort` that served the call, each `None` when the runtime does
not report it. A custom runtime may expose the requested `model` as an
attribute and returns `usage` with `input` including `cached`. The run ledger
keeps counts and identifier-shaped names only, and drops anything else.

## Inspect a schedule before registering it

Give each job a stable name, a private state directory and an argument list.
The fake writes a JSON description so you can check what would run.

```python
import sys
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from sdr_core.adapters.scheduler import select_backend

with TemporaryDirectory() as directory:
    job = select_backend("sample", backend="fake", state_dir=Path(directory))
    command = (sys.executable, "--version")
    job.install(timedelta(minutes=15), command)
    status = job.status()
    assert status.installed and status.argv == command
    assert status.every == timedelta(minutes=15)
    job.uninstall()
    assert not job.status().installed
```

For a system job, choose `launchd` on macOS, `windows` for Task Scheduler
or `cron` on Linux. The [backend selector](../src/sdr_core/adapters/scheduler/__init__.py)
uses those defaults with `auto`. Set `workdir` explicitly and use absolute
executable paths. Keep secrets out of the stored arguments. Check `status()`
after installation and call `uninstall()` on the same backend to remove the job.

## Connect an external prospect source

A source is any collector that searches for companies outside the CRM: a browser
extension, a directory export or a paid API. Write a class with the three methods of
`ProspectSource` in [base.py](../src/sdr_core/adapters/prospect_source/base.py). The
provider, its transport and its installation stay in your adapter.

1. Build a `SourceRequest` for a due block: the day, market, region, segment, query,
   language and attempt. Its `id` comes from those values. After a timeout, submit the
   same request again. A source must answer with the run it already has.
2. Translate the provider's answer into a `SourceState`. `UNAVAILABLE` means ask again
   later. `PAUSED` allows one `resume(source, request, approval)` with a `ResumeApproval`
   that names the same request. `BLOCKED` carries the provider's reason and is final. To
   search again, the operator raises `attempt`, which makes a new request. The guard
   trusts your adapter: keep reporting a blocked request as blocked and count each
   resume in `resumes`.
3. Give each company a stable `key` and report the name, site, city, two-letter country
   code, the addresses the company published and a `ContactStatus`. Leave unknown
   fields empty. The CRM treats all of it as untrusted text.

The example screens a finished request against an empty CRM. Only `TO_JUDGE` candidates
go to a model or a person.

```python
from datetime import date
from sdr_core.adapters.prospect_source import Candidate, FakeSource, SourceRequest, SourceStatus
from sdr_core.core.candidates import Screen, ScreenPolicy, screen
from sdr_core.core.model import ContactStatus, CrmState, SegmentId, SourceKey

found = ContactStatus.FOUND
source = FakeSource(
    [
        Candidate(
            SourceKey("a1"),
            "Osteria Uno",
            "https://uno.example",
            "Parma",
            "IT",
            ("info@uno.example",),
            found,
        ),
        Candidate(SourceKey("a2"), "Osteria Due", "https://due.example", "Parma", "IT"),
        Candidate(
            SourceKey("a3"),
            "Bistro Trois",
            "https://trois.example",
            "Lyon",
            "FR",
            ("salut@trois.example",),
            found,
        ),
    ]
)
request = SourceRequest(
    date(2026, 12, 14), "italy", "Emilia-Romagna", SegmentId("restaurants"), "osteria", "it"
)
state = source.submit(request)
assert state.status is SourceStatus.DONE and source.submit(request) == state
assert len(source.runs) == 1
outcome = screen(state.candidates, CrmState(), ScreenPolicy(countries=frozenset({"IT"})))
assert outcome == {"a1": Screen.TO_JUDGE, "a2": Screen.VERIFY_CONTACT, "a3": Screen.VERIFY_DATA}
```

In an integration, wrap the finished request in a `Lot` and use
[intake.py](../src/sdr_core/adapters/prospect_source/intake.py) with the configured
`OperationsProfile`:

- `survivors(store, rules, lot)` returns the candidates to judge. Screening uses the
  profile's optional `[screening]` table, the countries the market and the segment share,
  and `caps.shared_domains`.
- `settle(store, rules, lot, verdicts, now)` takes one verdict per survivor, keyed by
  source key: `{"decision": "admit", "email": ..., "source": ..., "evidence": ...}`,
  `{"decision": "discard"}` or `{"decision": "verify"}`. An admission needs one of the
  listed addresses, a page on the candidate's own site and evidence. A partial or invalid
  set raises and writes nothing.
- `settle` screens the lot again on the current CRM, so an opt-out recorded after the
  review removes its candidate. It writes one command that adds the admitted companies
  and records the block with its counts per outcome. The command ID comes from the
  request. After a lost answer, call `settle` again: a closed request returns its
  recorded result.

A block may close with no admitted company. Candidates without a usable address become
contact checks that outlive the block. List them with `sdr contact-checks` and close each
with `sdr close-contact-check` as `recovered`, `unreachable` or `excluded`. Closing never
adds a prospect. Add a recovered company yourself, with its source key.

## Accept a signed form submission

1. Build [SiteConfig](../src/sdr_core/adapters/site_intake.py) with at least
   32 bytes of private signing key material and separate frozen sets of
   allowed HTTPS pages, form names and languages. Keep the key server-side.
2. On the submitting server, encode exactly these JSON fields in UTF-8.
   Use integer `version` 1, a canonical UUIDv4 string for `id`, `page`, `form`,
   `language`, boolean `consent` set to true, `name`, `email` and `request`.
   Encode the bytes as single-line standard Base64. Sign the ASCII bytes of
   that Base64 string with HMAC-SHA256 and use lowercase hexadecimal output.
3. Check the envelope with `decode(config, block, signature)`. To add the
   prospect, call `intake(store, config, block, signature, is_suppressed=is_suppressed)`
   using `is_suppressed` from `sdr_core.core.suppression`. Only a lookup
   returning `None` permits intake. On a revision conflict, retry the entire
   intake with the same signed block so suppression is checked again.

The adapter adds the name and contact address. It does not save the request
text on the prospect. Reusing an accepted ID with changed content is rejected.

### Resumable source reviews

A trusted host can pass a finished response to
`sdr_core.adapters.prospect_source.stage(store, request, state, now)` while the
original market slot is due. Supply the same optional `region_reason` as for
`settle`. The host must associate the response with the request. The adapter
accepts only DONE and never starts, polls or resumes a search in this path.
Use ordinary settlement for a complete manual review.

The private `source-reviews` directory holds candidate data and partial verdicts.
Protect it like the CRM and include it in backups. Keep a single delivery cycle
writer per directory. The host screens the whole lot again on each turn, sends
only assigned survivors and validates their verdicts using the ordinary source
rules. The last checkpoint precedes the atomic ledger command. After a crash
a complete checkpoint can close without another model call. A closed request
is ignored even if cleanup failed. The block uses the original market day and
the prospects use their actual admission time. A later day keeps its own slot.

An altered response cannot replace a staged request. A different adopted
profile, unreadable checkpoint or already covered market day leaves the file
aside for operator review. Check these files after recovery or a profile change.
Restoring the original adopted profile permits its pending reviews again.
No live collector, provider unblock or automatic migration is included.
