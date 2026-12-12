"""One completed first contact per prospect per run."""

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Draft:
    subject: str
    body: str
    tokens: int | None = None


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def read_object(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    if not isinstance(data, dict) or not data:
        raise ValueError(f"{path}: expected a nonempty JSON object")
    return data


def read_run(path: Path, *, metered: bool = False) -> dict[str, Draft]:
    run = {}
    for domain, row in read_object(path).items():
        if (
            not domain.strip()
            or not isinstance(row, dict)
            or not all(isinstance(row.get(k), str) and row[k].strip() for k in ("subject", "body"))
        ):
            raise ValueError(f"{path}: expected prospect, subject and body for {domain!r}")
        tokens = row.get("tokens")
        if (metered or tokens is not None) and (type(tokens) is not int or tokens <= 0):
            raise ValueError(f"{path}: expected positive integer tokens for {domain}")
        run[domain] = Draft(row["subject"], row["body"], tokens)
    return run


def check_cohort(runs: list[dict[str, Draft]]) -> None:
    if any(run.keys() != runs[0].keys() for run in runs[1:]):
        raise ValueError("all runs must cover exactly the same prospects")
