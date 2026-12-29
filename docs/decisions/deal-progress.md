# Evidence and owner follow-up

Use the following payload with `update_deal` on an open deal. Substitute the
prospect ID and exact text from a linked reply. The same qualification and
request objects work with `confirm_reply` while resolving a message under review.

```json
{
  "prospectId": "P-42",
  "transition": "qualify",
  "qualification": {
    "need": {"value": "desks", "quote": "two desks", "messageId": "m1"},
    "timing": {"value": "May", "quote": "by May", "messageId": "m1"}
  },
  "request": {"type": "offer", "quote": "Please send a quote", "messageId": "m1"}
}
```

The five fields are need, timing, decisionMaker, budget and resources.
Each update merges facts and returns the stage and missing fields. Admission
checks each quote against the first stored body of a single-prospect human
reply, excluding quoted history. Quotes must contain 1 to 300 characters.
The operator judges whether the words support the value and explicit intent.
Web pages, phone notes and unavailable bodies cannot supply this proof.

Four fields qualify a deal. Two suffice with a direct offer or call request.
Discovery advances to qualified. A cancelled call returns to the appropriate
stage. A call request can go straight to the owner for scheduling. It does
not book a call or waive reply, language, suppression or consent checks.
Use handoff for a requested offer once qualified. The first qualifiedAt and
offeredAt survive later transitions. The funnel can read Deal.opportunity
even after closing. A booking or offer alone proves no qualification.

## Ownership and deadlines

Handoff is due in one profile workday. A later question can require an agent
answer while the handoff remains open. Queue and private report list
ownerPending and one ownerAlerts entry per deal after another workday.
Use alertId to deduplicate across reads. These are persistent views of open
work. They send no notifications and disappear when the task clears.

An unreceipted Sent copy from the shared sender on one open deal counts as
owner mail when it goes to a known contact or to an address that already
sent a human reply about the prospect. A copy with no other link joins the
prospect that address wrote about. Our own mailboxes never count, and a
forward to a colleague who never wrote stays out. This assumes only the
owner and CRM use that sender. Matching open attempts defer attribution until reconciliation.
An owner message with an English offer phrase or priced amount in the new
body records the offer, retains the message ID and clears the handoff.
Detection is heuristic. Review ambiguous mail and use offer_sent for a
missed offer. A duplicate offer_sent cannot reset the active schedule.

Offer follow-ups fall three and eight workdays after the local day of the
offer mail, even when the CRM reads it later. A late first follow-up leaves
at least one workday before the second. A manual offer preserves an
outstanding reply and starts the wait after that answer. After the second
follow-up the deal enters 90-day nurture.

The profile key `offer_follow_ups` in `[deals]` names who sends them. With
`owner`, the default, they are owner tasks. Owner mail on or after each due
date advances the task, and the CRM refuses agent reminders on an offer.
With `agent`, the offer starts the prospect wait of an agent nudge. The
queue lists each follow-up with offerMessageId, null for a manual offer.
The offer mail holds neither these follow-ups nor the resumption after
nurture. Any later owner mail hands the deal to the owner and does not
restart the count. The agent never writes to a blocked recipient: the
follow-up becomes an owner task that says so. A new choice moves pending
follow-ups between owner tasks and prospect waits on the same dates.

## Compatibility

Earlier public records need no qualification fields. Store reads move
imported string-only qualification maps to historicalQualification without
counting them. Empty new fields stay out of draft digests. Historical
commands retain their original results and rebuild under the previous
offer and handoff rules. Old offer reminders are blocked at admission unless the profile names the
agent.

## Reading the report

The all-time funnel counts a contacted prospect once at each milestone
reached or implied by a later outcome. Its qualified count includes booked
calls, offers and wins. The current qualified stage counts only deals still
at that stage. Use qualifiedAt for the first evidence-backed qualification.
