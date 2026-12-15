---
name: find-prospects
description: Use when the queue shows a prospecting block (prospectingDue) or needProspects. Says how to find companies from public signals, how to judge the candidates a source already collected, how to qualify them in two minutes and add them to the CRM.
---

# Finding new companies

Look for companies in an open segment (active or pilot) that have a reason, now, to want what
{{profile.company.name}} sells. The segments are in the profile's `segments/` folder. The
companies you must not contact are in `context.md`, under the excluded companies.

## When a source already collected the companies

A prospecting block may come with candidates that an external source collected. The CRM has
already screened them: duplicates, excluded companies, incomplete or doubtful records and
companies without a published address never reach you. Judge only the candidates you are
given. Do not search for the ones that are missing, and do not add companies of your own
to the same block.

Give one verdict for every candidate, keyed by its source key:

- `admit`: all four answers below are yes. Add `email` (one of the addresses listed for
  the candidate), `source` (the page of the candidate's own site that shows that address)
  and `evidence` (the signal and its date, in your words).
- `discard`: it does not fit the segment, or a disqualifier applies.
- `verify`: you cannot decide from the public pages. A person will look.

The CRM takes the verdicts only when every candidate has one and every admission is
complete. If it refuses them, read the reason, correct the file and give it again. The CRM
adds the admitted companies and records the block: do not run `sdr add-prospect` for them.

## Start from a segment and a signal

`sdr queue --lane research` shows each open segment with its quota and the companies ready to contact
(`ready`). Start where `ready` is lowest against the quota. A prospecting block names its
market, a region and a suggested segment. Search the suggested region first.

Pick one signal from the segment's `signals`, or one of these:

- a new or renovated site, shop or location;
- a job post for a role close to the problem we solve;
- a direct competitor that just did what we propose.

Use signals from the last 90 days. Start from the segment's `sources`. Write down the date
and the URL of each signal.

## Qualify in two minutes

Keep a company only if all four answers are yes:

1. Does it fit an open segment, read literally (`name`, `description`)? An excluded
   company does not, even with a fresh signal.
2. Is the signal current, specific, and backed by a URL?
3. Does the segment's `service` answer that signal?
4. Did the company itself publish a contact address?

Drop a company that matches a segment `disqualifiers` entry or that asked not to be
contacted.

## Person and address

Look for the deciding role (the segment's `roles`) on the about, team, contact and press
pages.

Use only addresses that the company published on its own page or in its own press release:
a generic inbox, or a personal address the company shows. Never build an address from a
name, guess it with a tool, buy it, or copy it from a social profile.

## Add the company

Add each qualified company with `sdr add-prospect`: name, site, country, language, email,
segment, the URL where you found the address, and the signal with its date. Add the
contact's name and role if you have them. Skip unknown or off segments and avoid duplicates.
If you find a duplicate, move on to the next company.

When a prospecting block is done, record it with the region, sources and companies you
added, even when you added none. If you changed the suggested region, explain why.
If you could not do the block, leave it due and write the reason in the checkpoint.

## How many

`needProspects` means the CRM needs companies. It does not lower the bar: all four answers
must still be yes. If no company passes, stop, write in the checkpoint what you searched
and what you dropped, and move on. Stay within twice the first contacts that today's cap
allows.
