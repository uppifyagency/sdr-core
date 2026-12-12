# Labels and experiments

## Labels

Each step 1 tells the CRM how it is written, with one label per dimension: how it opens,
what the subject looks like, how it ends. The allowed values and their meanings are in
`sdr queue` under `labels`. Pick the labels that describe the email you actually wrote. The
CRM adds the segment itself. The report counts positive replies per label and per segment.

## Experiments

An experiment compares two or three variants of one dimension, never two segments. If one
variant goes to restaurants and the other to offices, the result measures the segment, not
the style.

The CRM picks the variant, not you. It assigns one to each researched company, balanced
within each segment. The queue entry carries `arms`: for each dimension under test, the
label and the `rule`. Write that part of the email as the rule says and pass the label
unchanged. If the rule does not fit the company, mark the step as outside the experiment,
with the reason and the true labels. That step stays out of the count.

To declare an experiment, use `sdr experiment` with a new id, the dimension, and the
variants, each with a label and a rule. The rule describes a style in one sentence that
fits any company. Variants differ in one thing only. A new experiment on the same dimension
closes the old one.

Do not use a segment, a country or a service as a label. It says who receives the email,
not how the email is written.

## Reading the result

The report shows, per variant and per segment, the steps sent, the replies and the positive
replies. Below 30 sends per variant, treat the numbers as a hint. With 30 or 40 sends, a
difference of one or two replies may be chance. Write it as a hint: "fact 4 positive of
32, question 2 of 31, hint for fact, small sample".

The CRM stops an experiment by itself when one variant collects too many refusals or
opt-outs. Write that in the checkpoint and do not declare that variant again.

Opens are not measured: no tracking pixels, no tracked links.
