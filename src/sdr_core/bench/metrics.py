"""Human preference and descriptive run comparisons. See bench/README.md."""

from collections import Counter
from math import sqrt
from statistics import median

from .model import Draft, check_cohort
from .rules import signature, violations


def m1(key: dict, answers: dict) -> dict:
    n = len(key)
    if n < 5:
        raise ValueError("M1 requires at least 5 pairs")
    if answers.keys() != key.keys() or any(
        not pair.strip() or key[pair] not in ("A", "B") or answers[pair] not in ("A", "B")
        for pair in key
    ):
        raise ValueError("expected exactly one A/B choice per pair in both files")
    wins = sum(answers[pair] == side for pair, side in key.items())
    # Wilson score interval for a binomial proportion.
    z = 1.959963984540054
    p = wins / n
    center = (wins + z**2 / 2) / (n + z**2)
    radius = z * sqrt(n * p * (1 - p) + z**2 / 4) / (n + z**2)
    low, high = center - radius, center + radius
    return {
        "pairs": n,
        "new_choices": wins,
        "m1": f"{p:.2%}",
        "wilson_95": [f"{abs(low):.2%}", f"{high:.2%}"],
        "verdict": "new" if low > 0.5 else "base" if high < 0.5 else "inconclusive",
    }


def _run_metrics(run: dict[str, Draft]) -> dict:
    counts = Counter(rule for d in run.values() for rule in violations(d.subject, d.body))
    shapes = Counter(signature(d.body) for d in run.values())
    return {
        "m2": counts.total() / len(run),
        "m3": sum(d.tokens for d in run.values()) / len(run),
        "violations": dict(counts),
        "top_signature_share": max(shapes.values()) / len(run),
    }


def _summary(values: list[float]) -> dict:
    return {"median": median(values), "min": min(values), "max": max(values)}


def measure(base: list[dict[str, Draft]], new: list[dict[str, Draft]]) -> dict:
    check_cohort(base + new)
    runs = {"base": list(map(_run_metrics, base)), "new": list(map(_run_metrics, new))}
    report = {"emails_per_run": len(base[0]), "runs": runs}
    for metric in ("m2", "m3"):
        stats = {side: _summary([row[metric] for row in rows]) for side, rows in runs.items()}
        a, b = stats["base"], stats["new"]
        verdict = "inconclusive"
        if min(len(base), len(new)) >= 3:
            if b["max"] < a["min"]:
                verdict = "lower"
            elif b["min"] > a["max"]:
                verdict = "higher"
        report[metric] = {**stats, "new_vs_base": verdict}
    return report
