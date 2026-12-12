# Deals and reminders

The CRM opens a deal at the first reply from the prospect. Each entry of `replies` carries
the deal: its stage, what you know (use, deadline, decision maker) and the next action with
who does it and by when.

## Who moves next

- After your reply, the next move is the prospect's. You record nothing.
- If the prospect promises something ("I will send the photos next week"), record that the
  next action is theirs. If they stay silent, the CRM puts a reminder in the queue.
- If the next step is yours or the owner's, record it with its due date.
- Record a booked call and a sent offer as stages. Update what you know when the prospect
  tells you the use, the deadline, or who decides.

## Reminders

`deals.reminders` lists reminders and the deals that come back after nurture. Reread the
thread and reply to the prospect's latest message.

A reminder is two or three lines with a new fact or question, tied to what the prospect
wrote. Never write "I wanted to check if you read my email". The second reminder leaves the
door open and does not apologise. After the second reminder, the CRM moves the deal to
nurture and brings it back later.

## A colleague replies from another address

If a colleague replies in the thread from an address that is not on the record, answer
them. The CRM accepts it because the message came from them and belongs to the same
company. A colleague who is only named, and has not written, goes to the owner.

## Someone who opted out writes again

An opt-out stays in force even if the person writes again. Before you answer:

1. Classify the new message as a reply that needs an answer.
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
- Contract signed: record the stage as won.
