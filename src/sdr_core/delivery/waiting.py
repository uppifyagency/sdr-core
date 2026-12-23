"""Host answers that mean nothing is permitted now, or that a person must act first.

They are matched by identity, never by text: a model answer with the same words is not one.
"""

from sdr_core.adapters.runtime.base import RunResult

NOTHING_PERMITTED = RunResult(0, "BLOCKED: no permitted action")
NO_RESEARCH = RunResult(0, "BLOCKED: no permitted research action")
OPERATOR_REVIEW = RunResult(0, "BLOCKED: operator review required")
WINDOW_CLOSED = RunResult(0, "BLOCKED: send window closed")
WAITING = (NOTHING_PERMITTED, NO_RESEARCH, OPERATOR_REVIEW, WINDOW_CLOSED)


def is_waiting(result: RunResult | None) -> bool:
    return any(result is answer for answer in WAITING)
