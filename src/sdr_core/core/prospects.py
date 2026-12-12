"""Prospect commands."""

import dataclasses
import hashlib
from dataclasses import dataclass
from datetime import datetime

from sdr_core.core.codec import JsonObject
from sdr_core.core.model import (
    CommandId,
    CommandRejected,
    Contact,
    CrmState,
    Prospect,
    ProspectId,
    SegmentId,
    Stage,
)
from sdr_core.core.suppression import is_suppressed


@dataclass(frozen=True)
class AddProspect:
    name: str
    contacts: tuple[Contact, ...]
    website: str | None = None
    country: str | None = None
    segment: SegmentId | None = None


def add_prospect(
    crm: CrmState, payload: AddProspect, at: datetime, command_id: CommandId
) -> tuple[CrmState, JsonObject]:
    if not payload.contacts:
        raise CommandRejected("a prospect needs at least one contact")
    owners = {contact.email: p.id for p in crm.prospects.values() for contact in p.contacts}
    for contact in payload.contacts:
        blocked = is_suppressed(crm, contact.email)
        if blocked:
            raise CommandRejected(
                f"{contact.email} is suppressed ({blocked}): it cannot come back as a prospect"
            )
        if contact.email in owners:
            raise CommandRejected(
                f"{contact.email} already belongs to prospect {owners[contact.email]}"
            )
    first = payload.contacts[0].email
    prospect = Prospect(
        id=ProspectId("P-" + hashlib.sha256(first.encode()).hexdigest()[:12].upper()),
        name=payload.name.strip(),
        contacts=payload.contacts,
        created_at=at,
        website=payload.website,
        country=payload.country,
        segment=payload.segment,
    )
    prospects = {**crm.prospects, prospect.id: prospect}
    return dataclasses.replace(crm, prospects=prospects), {
        "prospectId": str(prospect.id),
        "stage": Stage.TO_CONTACT.value,
    }
