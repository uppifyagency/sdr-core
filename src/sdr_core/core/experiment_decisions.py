"""Explain a stopped trial using the response rates observed at its cutoff."""

from math import comb

from sdr_core.core.codec import JsonObject

MIN_SENDS = 30


def _fisher(a: int, n: int, b: int, m: int) -> float:
    """Two-sided exact probability conditional on both margins."""
    total = a + b
    observed = comb(n, a) * comb(m, b)
    weights = (comb(n, x) * comb(m, total - x) for x in range(max(0, total - m), min(n, total) + 1))
    return sum(weight for weight in weights if weight <= observed) / comb(n + m, total)


def decision(variants: list[JsonObject], guard: JsonObject | None) -> str:
    if guard:
        return (
            f"Stop using {guard['label']}. The safety guard recorded "
            f"{guard['negative']} refusals or opt-outs in {guard['sent']} sends."
        )
    counts = ", ".join(f"{v['label']} {v['replies']}/{v['sent']}" for v in variants)
    if any(v["sent"] < MIN_SENDS for v in variants):
        return f"No winner. Fewer than {MIN_SENDS} sends in at least one arm. Replies: {counts}."
    best = max(variants, key=lambda v: v["replies"] / v["sent"])
    p = max(
        _fisher(best["replies"], best["sent"], v["replies"], v["sent"])
        for v in variants
        if v is not best
    )
    evidence = f"Replies: {counts}. Largest two-sided Fisher p={p:.4g}."
    if p < 0.05:
        return f"Winner: {best['label']}. {evidence} Keep this rule: {best['rule']}"
    return f"No winner. The difference is inconclusive. {evidence}"
