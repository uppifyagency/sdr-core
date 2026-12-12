# Compare two first-contact prompts offline

Start with the fictional sites in [corpus](corpus). Freeze the prospect list, model,
settings, tools, cache policy and run count before generating anything. Change only the
prompt or skill. Alternate versions and retain every run, including failures. If any
run failed, skipped work or hit a different cache, investigate before comparing.
The bench reads completed drafts. It never invokes a model or sends mail.

Save each run outside the checkout as one UTF-8 JSON object with one draft per
prospect. Use the same domain keys across all files. For example, one entry looks like

```json
{
  "lantern-yard-commons.example": {
    "subject": "the print shop floor",
    "body": "I saw the studio plans. Which desks move most often?",
    "tokens": 460
  }
}
```

## Blind preference (M1)

Choose the run index in advance. Use at least five distinct prospects and keep
version labels out of the drafts and domain keys. The text itself stays visible.

```sh
sdr bench pairs base1.json new1.json round
# Give the reviewer only round/review.html. Keep round/key.json private.
sdr bench m1 round/key.json answers.json
```

Open the page locally, select A or B for each prospect and download the complete ballot
before closing. Each fresh directory has shuffled prospects, balanced random sides
(difference at most one) and random pair IDs. The key maps each ID to the new side.
The ballot maps the same IDs to choices. Missing, extra or duplicate votes invalidate it.
Token counts are optional here.

M1 counts matches divided by pairs. Use the 95% Wilson interval as a guide assuming
independent choices. Prefer a version only when the interval excludes 50% in its
favor. Eight of ten gives 80% with an interval of 49.02–94.33%, still inconclusive.
Below five pairs the command refuses to score. Repeated judgments on similar drafts
can be correlated. This measures a reader's preference on these prospects.

![One sample pair in offline Chrome](review.png)

## Automatic checks (M2 and M3)

```sh
sdr bench measure --base base1.json base2.json base3.json --new new1.json new2.json new3.json
sdr bench signature body.txt
```

- **M2** divides the total number of broken rules by emails. Each rule counts once
  per draft. The default checks cover a 2–5 word subject, reply prefixes, English
  sales terms, exclamation marks, multiple HTTP links, explicit currency amounts
  and exactly one question mark outside body URLs. See per-run violation counts.
  These are heuristics for a no-price profile, independent of send policy.
- **M3** divides total tokens by emails. Supply a positive integer per draft from
  usage logs, including input, output and retries on the same accounting basis.
  Check the underlying logs for duplicated or partial runs. Matching domain sets
  cannot establish that the same work was done or that files are independent.
- **Comparison rule fixed before measurement.** For each metric summarize the run
  means by median and observed minimum–maximum. Report lower or higher only with at
  least three independent runs per side and strictly disjoint ranges. Touching or
  overlapping ranges and fewer runs are inconclusive. This is a descriptive rule,
  without a significance claim. Three historical repeats used 2.62, 4.07 and 4.27
  million tokens, a spread of (4.27 − 2.62) / 4.27 ≈ 39% of the maximum. A single
  cheap run can reflect noise. Lower usage alone says nothing about preference.
- **Structure** is a separate diagnostic. The English/Italian classifier records
  the first matching move per sentence or line, retaining repeats and marking unknown
  moves as `other`. The top signature share is the fraction of emails with the most
  common sequence. Different prose may match the same cues.
