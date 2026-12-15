---
name: clean-sending
description: Use before every send, and when a bounce, an opt-out or a complaint arrives. Says what keeps the mailbox out of spam folders and the company within the law, and which of these limits the CRM enforces.
---

# Sending clean

The agent sends from one mailbox, {{profile.mailboxes.send}}. If that mailbox lands in spam
folders, the agent stops working for everyone who uses it.

## Limits the CRM enforces

The CRM refuses a step that breaks one of these limits, and the refusal says until when:

- the send window, on workdays only;
- the daily cap, which ramps up week by week and starts over after a pause;
- the burst limit: a few steps in a short window;
- the per-domain limit per day;
- a mailbox that has not synced recently;
- an address that opted out, bounced or refused;
- a text equal or close to one already sent to someone else.

`sdr queue --lane outreach` shows how many steps you may reserve now (`sendableNow`). Prepare and reserve
one step at a time, up to that number. At zero, end the outreach run.
Only an unscheduled run without a lane may continue with replies or research.
Do not wait and do not work around the limit: the next run picks up the work.

The cap is a ceiling, not a target. Fifteen good emails beat forty weak ones.

## Text

- Write each email for its recipient.
- Plain text, at most one link, no attachments, no images, no shortened links.
- No tracking pixels and no links with tracking parameters. Only replies are measured.
- Every first contact ends with the exit line from `voice.md`.
- One recipient per email. Never use BCC.

## Addresses

Use only addresses the company published on its own site or in its own press release, with
the URL saved in the record. Never guessed, built or bought addresses, and never private
personal addresses.

## Stop at the first negative signal

Record the event, and the CRM blocks the address for every later step:

- an opt-out, in any form or language: record it first, before any other action of the run;
- a permanent bounce;
- a refusal or an irritated tone;
- "how did you get my address": answer with the true source and offer to remove it.

Two permanent bounces or one spam complaint in a day usually mean that one source of
addresses is wrong. Stop first contacts until the next day, and write it in the report.

## Law

The exit line sits in the body of every first contact. The CRM appends the legal footer
that the profile sets for the recipient's country. Do not write a footer yourself.
