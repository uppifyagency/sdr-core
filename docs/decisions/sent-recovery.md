# Recovering an uncertain send

A transport error can leave a reservation in `sending` or `unknown`. A saved
receipt still takes precedence. The reader already checks the entire Sent
folder for a unique matching copy and can recover acceptance even when the
transport lost its reply. Those checks remain in force.

## When absence is useful

Only enable negative recovery when the sending account files **every** accepted
message in the monitored Sent folder within an hour and retains those copies.
That guarantee must cover all open attempts, including those made before a
restart. Leave the default off if users can delete copies, filters can hide
them, the sender changed, or delivery can still be in progress after an hour.
SMTP alone offers no such guarantee.

A trusted host using Gmail API and IMAP can opt in when constructing the binding.

```python
mail = MailBinding(rules.profile, gmail_config, readers, authoritative_sent=True)
delivery = Delivery(store, profile_directory, mail, clock)
delivery.sync()
```

The normal cycle calls the same sync. A standalone outcome lookup cannot
establish absence. The CLI and untrusted command interface cannot supply an
outcome or enable the guarantee.

## What the reader checks

* The scan starts at least one hour after the reservation. It reads Sent from
  the beginning through the last page, finishes every monitored inbox and
  leaves quarantine empty. Interrupted scans contribute no negative decision.
* Another outbound message from this account must be dated strictly after
  reservation and no later than scan start. A future date cannot serve as proof.
  Missing dates, ambiguous headers, missing recipient or thread information,
  and gaps in recently observed outbound history prevent recovery.
* A possible copy wins over absence. From ten minutes before reservation,
  rounded down to the second, any Sent message to the actual recipient
  (To, Cc or Bcc, including plus tags) or on the same thread keeps the attempt
  open unless positive reconciliation succeeds. A matching wire ID, a direct
  reply referencing it or a conflicting candidate also prevents negative closure.
* The reservation must follow the latest operations configuration. The reader
  checks the current attempt, prospect and receipt journal again before writing
  against the inspected CRM revision.

## Effect and replay

The trusted reader records a failed outcome with the account, scan start and
later message ID. The ledger replays that decision without reading mail.
An ordinary failure still triggers the configured review hold. Only the
attempt proven absent is exempt. It releases its capacity and leaves the same
sequence step eligible for a new draft when due. Recovery itself never sends.
Other failures, suppression, consent, replies, evidence requirements and
dispatch checks continue to apply. Older records omit the optional evidence.
