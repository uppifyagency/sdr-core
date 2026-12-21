# Reply hours and scheduled web searches

Add either optional table to the trusted profile.toml and apply the updated
operations profile before starting the host. Existing profiles keep unrestricted
inbound reply hours and their existing source configuration. Replay reads the
profile stored with each configuration change.

```toml
[reply_window]
start = "08:00"
end = "22:00"

[web_search]
language = "en"
web_first = true
```

## Reply hours

Schedule the heartbeat every day. The reply window uses the profile time zone,
includes the opening minute, excludes the closing minute and must contain the
entire send window. Overnight windows are unsupported. Outside reply hours the
scheduled cycle returns idle before scanning mail. Inside reply hours on a holiday,
a weekend outside the work calendar or after business hours, only pending agent
replies can run. Schedule automatic reports inside business hours.

The existing lane order gives replies priority. An unchanged queue can still stall
after three starts. A newly prepared reply now counts as progress, so a ready
answer can run immediately. A reply still needs a reviewed draft, the actual
inbound thread, a fresh mailbox and all existing eligibility checks. The host
rechecks reservation at dispatch. First contacts, sequence steps and reminders
remain subject to business hours. An uncertain delivery never authorizes a retry.

## Web collection

Use Delivery.cycle with a runtime capable of public web search and enable
observed quota in the host state directory. The offline demo cannot search.
The snapshot-only runner has no authority to collect or persist candidates.
The host needs a fresh mailbox, an active cycle, business hours and a fresh
quota observation with at least 50 percent left in both windows. Keep refreshing
observations during research. The normal research deadline is capped at business
closing time. A web assignment allows two candidates, or four when both windows
have at least 70 percent left.

One collection turn covers one due market, its next region and suggested segment.
With `web_first = true`, the host selects due web searches first, even if Ghost
Map covers every market. Next it processes `toResearch` dossiers. When neither
is eligible it resumes rotation across dossier reviews, source lots and
classification. Neither priority task advances that rotation. A sustained
dossier backlog can delay lower-priority work.

Omit `web_first` or set it to false to alternate collection with existing
account work and give matching areas to Ghost Map. In both modes pending reviews
and existing Ghost Map request markers for configured areas protect their market
for that date. The host checks again before staging web results. A held request
cannot trigger a web retry. A web attempt marker is created before
the runtime starts. Failure leaves the block due for operator attention and
prevents another automatic web attempt for that market on the same local day.

The runtime returns public source URLs and candidates. Missing evidence, a
provider block, stale state or an invalid result cannot close a block. The host
checks URL syntax and result structure. It cannot independently verify page
contents. Even zero findings require sources. Collection stages a source lot.
A later review applies the existing screening and evidence rules before the
ledger records the block and any admissions together. Admission grants no
permission to send. The normal dossier and outreach checks still apply.

Run `pytest -q tests/test_reply_dispatch.py tests/test_research_batches.py tests/test_ghost.py`
for synthetic examples of dispatch, quota changes, source rotation and replay.
