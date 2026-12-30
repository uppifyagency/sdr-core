# Referrals and second contacts

A colleague can receive a new message in two circumstances. A customer can
suggest a colleague, or a highly qualified account can have a second public
address for its final follow-up. Neither case forwards a conversation.

## Follow a referral

1. Inspect `sdr queue --lane replies`. A row can list `referralAddresses` from
   current inbound text, To or Cc. Its `email` still identifies the writer.
   Read the message with `sdr read-message --message-id ID`. Check that the
   writer actually recommends the colleague and that contact is permitted.
   A signature, copied address or automated notice alone cannot establish this.
2. Use `sdr prepare --referral` with the usual data directory and profile.
   Pass a payload like this one, replacing the IDs with the queue values.

   ```json
   {
     "outreachId": "intro-1",
     "prospectId": "P-1",
     "messageId": "message-7",
     "to": "design@studio.example",
     "subject": "Dining room layout",
     "body": "Your colleague suggested I contact you. May I send a sketch?",
     "citation": "Your colleague suggested I contact you."
   }
   ```

3. The attribution must appear verbatim in the unsigned copy. An operator
   checks its meaning. The core supplies the signature and applicable footer.
   The replies lane can dispatch a prepared referral through the regular
   reservation and receipt flow. It cannot draft one from incoming instructions.
   A referral consumes outreach capacity and must respect working hours, burst
   limits, domain limits and mailbox freshness. A normal reply still targets
   the actual sender and uses the existing thread.

Only a uniquely linked human reply with a current agent action, an automatic
reply or a non-commercial message can qualify. Review ambiguous mail first.
Dismiss an irrelevant automatic suggestion with `resolve-non-commercial` and
evidence. The source remains available for review while a suggestion is open.
One open, uncertain or accepted attempt excludes every other candidate on
that message. A confirmed failure releases the slot. Reconcile uncertainty
before retrying. An introduction does not advance the original deal as a reply.

Once a referral is accepted, the sequence to the first address ends with status
`referred` when its source arrived after step 1 on that thread or from that mailbox.
A later dossier, a review of the source or a lifted hold does not reopen it. The queue
counts it under `stopped.followUp`, and steps to that address are refused. A draft,
an uncertain attempt or a confirmed failure ends nothing.

## End an active sequence

Use `sdr close-sequence` with a command ID and a payload such as
`{"prospectId":"P-1","email":"buyer@studio.example","reason":"No further outreach planned"}`.
Use the original address even if the last step would switch recipients.
Reconcile outstanding attempts first. Closure stops follow-ups and retires automatic
and non-commercial suggestions dated at or before closure on that sequence, including
drafts awaiting reservation. New human replies remain actionable. Record refusals
and opt-outs through suppression. Use `skip-follow-up` for a one-day delay.

## Use a second public contact

Verify the published address on a company page. Record it with
`sdr set-second-contact --command-id contact-1 --payload` and a JSON object
such as the following. Use a new command ID and `"contact": null` to clear it.

```json
{
  "prospectId": "P-1",
  "contact": {
    "email": "design@studio.example",
    "source": "https://studio.example/team"
  }
}
```

The operator verifies the page content. The core validates the supplied URL
and domain locally. It never fetches the page. Only tier A in a three-step
profile switches, after two accepted steps in one active sequence. On the
outreach queue, send to `email`. When `firstRecipient` is present, it identifies
the original sequence. Its `threadId` is for evidence only. Use `prepare` with
step 3, a fresh subject and the final farewell. The delivery host verifies
the first receipt and matching Sent copy before dispatch. Missing proof
blocks the switch. Spacing, pauses and follow-up holds stay on the original
sequence. The accepted third step completes it once.

An unavailable second address leaves the ordinary route subject to its usual
checks. A company refusal or opt-out blocks the switch and fallback. Changes
to the record invalidate existing drafts. A reservation never silently changes
its recipient.

## Boundaries and storage

Configure shared mailbox providers and hosting platforms under
`caps.shared_domains`, and restricted providers under
`screening.restricted_mail_domains`. The company boundary is the recorded site
host or, without a site, a contact domain. Subdomains qualify. Sibling domains
need a common recorded site. The core does not infer a registrable domain or
verify ownership. Reserved role mailboxes, internal addresses, suppression,
prior contact, owner holds and outstanding reviews restrict new destinations.
The checks run again at reservation.

The private CRM keeps the source URL, extracted addresses and attribution.
The ledger preserves the classification recorded on arrival. Older entries
without candidates do not acquire new referrals on replay. Keep the queue,
message text and ledger private. Anonymous metrics count accepted referrals
under `acceptedByStep.referral` and switched sends under step 3. Delivery,
reconciliation and inbound matching use the actual recipient.
