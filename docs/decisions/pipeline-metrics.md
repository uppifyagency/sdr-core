# Reading the daily pipeline report

Run `sdr report --profile profiles/corvino-labs --data-dir .sdr-demo` after the demo
has collected receipts. The daily owner snapshot renders the same measures. An
incomplete mailbox can understate replies. Reading the report changes no records.

- `funnel` counts distinct prospects with an accepted sequence step across the
  available history. Replies include refusals and opt-outs. Interest uses the
  commercial reply classification. Qualification includes booked calls and
  recorded opportunities. Offers include wins. Each later stage implies all
  earlier stages. The report uses retained qualification and offer timestamps
  when available. Older records cannot recover milestones erased by a later
  stage change. These counts describe the cohort without attributing causality.
- `replyTime` covers the report date and 27 preceding local dates. Each inbound
  commercial reply is matched by message ID to its earliest accepted answer.
  Median and maximum use the profile's working hours. Unanswered messages are
  counted separately. Empty samples have null durations. The anonymous metrics
  export retains its existing prospect-based timing and pending-age semantics.
- `firstContactsStalled` appears as an alert after two workdays since the
  last accepted first step, counting today and skipping profile closures.
  A follow-up cannot reset it. A new workspace has no baseline until its
  first acceptance.

## Experiment decisions

The queue, assignment, preparation, send check and report use the operation
time. A stale allocation must be prepared again. Existing label totals include
all recorded dimensions and sends outside a trial. The earliest of replacement,
the existing safety guard, 28 elapsed days or the last arm's 100th accepted
first step ends a trial. The triggering send counts. The guard wins ties.

The report derives `closedAt`, `closeReason` and `decision` from evidence on
each read. It needs no scheduled write or ledger migration. Later sends and
replies dated after closure cannot change the decision. Backfilled evidence or
corrected classifications can change a reconstructed result. The guard reports
the adverse counts. Otherwise every arm needs 30 sends and the highest reply
rate must beat every alternative in a two-sided Fisher exact test at p < 0.05.
This is advisory, with no multiple-comparison adjustment or automatic rule
deployment. Positive deal milestones remain a separate descriptive measure.
