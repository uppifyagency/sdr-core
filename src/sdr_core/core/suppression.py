"""Suppression list. A stub until the suppression commands land: nothing is suppressed."""

from enum import StrEnum

from sdr_core.core.model import CrmState, EmailAddress


class SuppressionReason(StrEnum):
    OPT_OUT = "opt_out"
    HARD_BOUNCE = "hard_bounce"


def is_suppressed(state: CrmState, address: EmailAddress) -> SuppressionReason | None:
    return None
