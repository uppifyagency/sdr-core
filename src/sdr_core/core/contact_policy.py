"""Admission rules for new outreach. Never reinterpret a committed send during replay."""

import re
from datetime import datetime

from sdr_core.core import activity, owner, suppression
from sdr_core.core.model import (
    CommandRejected,
    CrmState,
    EmailAddress,
    ProspectId,
    SuppressionReason,
)

_RESERVED = re.compile(
    r"(?:^|[._+-])(?:press|presse|prensa|stampa|ufficiostampa|media|pr|bookings?|buchungs?"
    r"|buchungen|reservations?|reservas?|reservierungs?|reservierungen|reserveringen"
    r"|prenota|prenotazion[ei]|support|supporto|assistenza|help|helpdesk|customer[._-]?"
    r"(?:care|service)|servizioclienti|(?:do[._-]?not|no)[._-]?reply)(?=$|[._+-])",
    re.I,
)


def reserved_mailbox(address: str) -> bool:
    return bool(_RESERVED.search(address.strip().rpartition("@")[0]))


def check_contact_policy(
    crm: CrmState, pid: ProspectId, to: EmailAddress, step: int, at: datetime
) -> None:
    if reason := suppression.is_suppressed(crm, to):
        raise CommandRejected(f"{to} is suppressed ({reason})", "suppressed")
    if step == 1 and reserved_mailbox(to):
        raise CommandRejected("reserved mailbox for first contact", "reserved_mailbox")
    prospect = crm.prospects.get(pid)
    if not prospect or not crm.policy:
        return
    if (
        step == 1
        and crm.operations
        and crm.operations.dossier.track_access
        and prospect.dossier
        and prospect.dossier.choices.get("access") == "generic"
        and to != prospect.contacts[0].email
    ):
        raise CommandRejected("verify the primary published mailbox first")
    blocked = {
        b.address
        for b in crm.suppressions.values()
        if b.message_id not in crm.reviewed
        and b.reason in (SuppressionReason.REFUSAL, SuppressionReason.OPT_OUT)
    }
    if blocked:
        shared = frozenset(crm.policy.shared_domains)
        domain = to.rsplit("@", 1)[1]
        site = owner._company_host(prospect, frozenset(), shared)
        if any(c.email in blocked for c in prospect.contacts) or (
            shared.isdisjoint(owner._hosts(to))
            and any(
                address.endswith("@" + domain) or (site and site in owner._hosts(address))
                for address in blocked
            )
        ):
            # Keep the more specific hold when a message still needs a decision.
            if crm.operations:
                activity.check_step(
                    crm, crm.operations, activity.index(crm, crm.operations), pid, to, step, at
                )
            raise CommandRejected("company declined outreach", "company_declined")
    day = crm.policy.calendar().local_date(at)
    skip = crm.follow_up_skips.get(to)
    if skip and skip.prospect_id == pid and skip.step == step and day < skip.until:
        raise CommandRejected(f"follow-up skipped until {skip.until}", "skipped")
