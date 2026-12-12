# sdr-core

An open-source core for autonomous B2B sales agents (BDR/SDR): research, first contact, follow-ups, replies, opt-out and deal tracking, with the rules enforced in code rather than in the prompt.

Work in progress. Not ready for use.

## Development

Install the package with its dev dependencies with `pip install -e '.[dev]'`. Run the tests with `pytest`, and run `sdr verify` before you push: it checks the repo layout and runs the privacy lint, which rejects real email addresses, hostnames and Calendly links. CI runs the same checks. To lint staged files on each commit, install `pre-commit` and run `pre-commit install`.
