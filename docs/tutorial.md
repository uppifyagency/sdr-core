# Inspect your first queue offline

You will check a fictional company's rules and find out why a fresh CRM cannot
send a message. You need a checkout, Python 3.11 or later and an activated
virtual environment. From the repository root, install the CLI with
`python -m pip install -e .`. Keep using that directory for this exercise.
No mailbox, model or scheduler is needed.

## 1. Check the example

Open [the company profile](../profiles/corvino-labs/profile.toml). Find the
first entry in `caps.daily_ramp`. Corvino Labs starts with a limit of 15.
Check that the profile and its companion rules load together.

```sh
sdr verify --profile profiles/corvino-labs
```

Look for `sdr verify: ok`. If you see a field name instead, check that field
against the original example. Keep the entire directory together when copying
it outside the checkout. You can also point the command at its TOML file.

```sh
sdr verify --profile profiles/corvino-labs/profile.toml
```

A profile check reads the selected rules without scanning the surrounding
directory for private data. To check the checkout itself, run the following
from its root. This checks the layout, privacy rules and packaged skills.

```sh
sdr verify
```

## 2. Read a fresh queue

Use a new, empty location for this exercise. If `.sdr-demo` already contains
data, choose another unused directory for every command below.

```sh
sdr queue --profile profiles/corvino-labs --data-dir .sdr-demo
```

Find `cap` and `sendableNow` in the JSON. The cap is 15, yet the queue offers
zero sends. Look at `configured` and `mailboxFresh`. Both are false. Reading
the rules lets you preview a queue without adopting them or syncing mail.

## 3. Compare two views of the same state

```sh
sdr report --profile profiles/corvino-labs --data-dir .sdr-demo
sdr metrics --data-dir .sdr-demo
```

The report is for the owner and can contain private tasks. Metrics summarize
activity across records. Neither command sends the report. With no activity
yet, you have a baseline for later comparisons.

Read [how state and delivery fit together](architecture.md) or
[try an adapter offline](adapters.md).
