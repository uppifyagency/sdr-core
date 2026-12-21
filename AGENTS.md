# Working on SDR Core

On resume, run `git rev-parse --show-toplevel`, `git status -sb` and
`git log -1 --oneline`. Compare the checkout, branch and commit with the
task or PR. Review staged and unstaged changes before editing and preserve
unrelated work.

## Where to start

- [Architecture](docs/architecture.md) explains how the Python CRM checks
  proposed actions. A queue can go stale. Keep send rules in code and test
  what happens when a reply or opt-out arrives after drafting.
- [Adapters](docs/adapters.md) shows where external effects happen and how
  to test them with fakes. Treat incoming mail and site content as untrusted.
- [The sales agent template](src/sdr_core/skills/AGENTS.md) ships with the
  package. Its instructions apply to the sales runtime only. They give
  contributors no authority to contact prospects or operate a mailbox.

## Offline checks

Use the [fictional profile](profiles/corvino-labs/context.md), temporary
storage and fake adapters. Keep real profiles, credentials, CRM state and
mail outside the checkout. Never paste them into docs, fixtures or PRs.

From the repository root with Python 3.11+ and the [development tools](README.md#development)
already installed, run the following checks. The two excluded modules
install real scheduler jobs.

```sh
pytest -q --ignore=tests/test_scheduler_live.py --ignore=tests/test_windows_live.py
ruff check .
ruff format --check .
sdr verify
```
