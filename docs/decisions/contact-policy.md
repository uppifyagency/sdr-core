# First contact and follow-up timing

## Which address qualifies

The example profile gives two points each to a verified decision maker and a
published general business address. In each segment the queue prefers a decision
maker, then sorts by score. Segment rotation, daily and domain caps, evidence,
ownership, suppression, timing and the other qualification rules still apply.
A generic address alone triggers neither a targeted search nor a 30-day pause.

To adopt this policy, set `track_access = true` at the top of `dossier.toml`,
allow both `decision_maker` and `generic` in `first_contact.require.access`,
give them equal points and remove `access` from `search_first`. Adopt the changed
operations profile. Existing snapshots keep their own rules. Existing parks
remain in force because they can represent an operator decision.

Verify the exact primary mailbox on the company's page and include that URL in
the research sources. The CRM checks the recorded prospect identity and the
source host against the company website or, if absent, the mailbox domain.
A changed identity or missing matching source sends the account back to research.
The check runs offline. A researcher must still read the page and verify the
recipient, authority and permission to contact. Publication alone grants no consent.

The queue, preparation and reservation reject dedicated press, booking, support
and automated mailboxes for step 1. Matching uses complete local-part tokens
separated by dots, underscores, plus signs or hyphens, including prefixed roles.
The vocabulary is finite. A refusal or opt-out also blocks sequence outreach
through another contact on the record or a matching business domain. Configure
shared providers in `caps.shared_domains` to avoid grouping unrelated users.
A human dismissal of unrelated mail removes the company inference while the
sender's own suppression remains. Replies retain their existing checks.

## Compare first contacts

The CRM copies the observed access level onto step 1. Do not send an `access`
label in a draft. Read `labels.access` in `sdr report` for sent, replies, positive
and negative counts by group and segment. Only sent first steps with the label
contribute. Later research leaves the observation unchanged. This comparison is
observational. The groups differ in priority and may differ in other ways.

## Defer one due follow-up

Run `sdr skip-follow-up --data-dir DIR --command-id delay-42 --payload JSON`
on the configured CRM. Replace JSON with a quoted object like this one.

```json
{"prospectId":"P-42","email":"info@hall.example","reason":"Check stock tomorrow"}
```

Use the prospect and email from a due follow-up. Supply a reason of 1–500
characters. Retry the same payload with the same command ID. The command log
preserves the reason and time. The queue counts the step under
`deferred.followUp.counts.skipped` until the next local calendar day. A prepared
draft cannot be reserved during the delay. The command neither sends mail nor
advances the sequence. It rejects future, stopped and in-flight steps.

The existing cadence uses the later of the original planned date and the
previous actual send plus the profile gap. With days 0, 4 and 11, a second
send on day 7 moves the third to day 14. The next send still needs a workday,
an open window and all usual checks. Process refusal and opt-out messages through
mail ingestion or record a suppression with evidence. A skip reason is an
operator note and never changes suppression or resolves a reply.
