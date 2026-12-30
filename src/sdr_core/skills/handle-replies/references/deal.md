# Deals and reminders

The CRM opens a deal at the first commercial reply from the prospect. Read its
`stage` and `nextAction` in the reply's `deal`. A message awaiting classification
can have no deal.

## Qualifying a deal

Use `sdr update-deal` with transition `qualify` or include the same fields in
`sdr confirm-reply`. For each known field in `qualification` (need, timing,
decisionMaker, budget, resources), give a value, a verbatim quote of up to 300
characters and the source messageId. For an explicit request include `request`
with type `call` or `offer`, quote and messageId. Never fill gaps by guessing.

Four fields qualify, or two with an explicit request. Ask about one missing
field at a time. A direct call request can go ahead immediately. Pass proposed
times to the owner even before qualification. Send an offer follow-up only
when `deals.reminders` lists it. Otherwise it belongs to the owner.

## Who moves next

- After your reply, the next move is the prospect's. You record nothing.
- If the prospect stays silent, the CRM schedules reminders.
- Use `sdr update-deal` with `prospectId` and `transition`. For `handoff`, include
  the owner's `action`. For `nurture`, include `reason` and `resumeOn` (optional for
  `supplier`). Use `book_call` for a booked call and `offer_sent` for a sent offer.
  If you still owe the prospect an answer, it stays your next move: answer first.
- Use `hand_back` only when {{profile.owner.name}} asks you to take a conversation again.
- Close with `won` or `lost`. Include `reason` and `evidence` for a loss.

## Reminders

`deals.reminders` lists reminders and the deals that come back after nurture. Reread the
prospect's latest message and our last send with `sdr read-message --message-id`, using the
reminder's `replyTo`. Then reply to that message.

A reminder is two or three lines with a new fact or question, tied to what the prospect
wrote. Never write "I wanted to check if you read my email". The second reminder leaves the
door open and does not apologise. After the second reminder, the CRM moves the deal to
nurture and brings it back later. After two returns without an answer, the last reminder
closes the deal as lost for `silence`. It opens again if the prospect or the owner writes.

A reminder with stage `offer` follows up an offer from {{profile.owner.name}}. Read the
offer with `sdr read-message --message-id` using its `offerMessageId`, when present. Start
from what the offer proposes: answer a likely doubt or add one detail it left open. Never
change its price, terms or dates, and never send a new offer.

A message written just before one of our sends and read after it comes back to you as a
new message to answer.

`deals.blocked` lists reminders that nobody can send, with the reason. Do not work on them:
report them to {{profile.owner.name}}.

## A colleague replies from another address

If a colleague replies in the thread from an address that is not on the record, answer
them. The CRM accepts it because the message came from them and belongs to the same
company. A colleague who is only named, and has not written, goes to the owner.

## Someone who opted out writes again

An opt-out stays in force even if the person writes again. Before you answer:

1. If the message is under review, mark it as a reply with `sdr confirm-reply`.
2. Release the address with `sdr release`, naming that message and what it asks.
3. Reply to that message.

The CRM refuses the release if the message came before the opt-out, came from another
address, was followed by a later no, or if the address asked for its data to be deleted. In
those cases, do not answer, and pass the message to the owner. A hard bounce is never
released.

## Closing

- A clear no or an opt-out: record it. The CRM closes the deal.
- "We already have a supplier", without a no: nurture for six months.
- Lost for another reason: record the stage as lost, with the reason and the evidence.
- Contract signed: record the stage as won. Later mail from that customer goes to
  {{profile.owner.name}}.
