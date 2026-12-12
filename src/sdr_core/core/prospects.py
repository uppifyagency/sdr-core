"""Prospect commands."""

import hashlib
from dataclasses import dataclass, replace
from datetime import datetime

from sdr_core.core.codec import JsonObject
from sdr_core.core.model import (
    CommandRejected,
    Contact,
    CrmState,
    Prospect,
    ProspectId,
    SegmentId,
)
from sdr_core.core.suppression import is_suppressed


@dataclass(frozen=True)
class AddProspect:
    name: str
    contacts: tuple[Contact, ...]
    website: str | None = None
    country: str | None = None
    segment: SegmentId | None = None


@dataclass(frozen=True, kw_only=True)
class EditProspect(AddProspect):
    prospect_id: ProspectId


def _save(crm: CrmState, prospect: Prospect) -> tuple[CrmState, JsonObject]:
    emails = {contact.email for contact in prospect.contacts}
    # Allow corrections to an existing record without re-admitting a blocked address.
    current = crm.prospects.get(prospect.id)
    retained = {contact.email for contact in current.contacts} if current else set()
    for contact in prospect.contacts:
        if contact.email not in retained:
            reason = is_suppressed(crm, contact.email)
            if reason is not None:
                raise CommandRejected(f"{contact.email} is suppressed ({reason})")
    for other in crm.prospects.values():
        if other.id == prospect.id:
            continue
        for contact in other.contacts:
            if contact.email in emails:
                raise CommandRejected(f"{contact.email} already belongs to prospect {other.id}")
    return replace(crm, prospects={**crm.prospects, prospect.id: prospect}), {
        "prospectId": str(prospect.id),
        "stage": prospect.stage.value,
    }


def add_prospect(crm: CrmState, payload: AddProspect, at: datetime) -> tuple[CrmState, JsonObject]:
    if not payload.contacts:
        raise CommandRejected("a prospect needs at least one contact")
    first = payload.contacts[0].email
    prospect_id = ProspectId("P-" + hashlib.sha256(first.encode()).hexdigest()[:12].upper())
    # An edit can release the original email without releasing the prospect's identity.
    if prospect_id in crm.prospects:
        raise CommandRejected(f"{first} already belongs to prospect {prospect_id} as its ID seed")
    prospect = Prospect(
        id=prospect_id,
        name=payload.name.strip(),
        contacts=payload.contacts,
        created_at=at,
        website=payload.website,
        country=payload.country,
        segment=payload.segment,
    )
    return _save(crm, prospect)


def edit_prospect(
    crm: CrmState, payload: EditProspect, at: datetime
) -> tuple[CrmState, JsonObject]:
    current = crm.prospects.get(payload.prospect_id)
    if current is None:
        raise CommandRejected(f"unknown prospect {payload.prospect_id}")
    updated = replace(
        current,
        name=payload.name.strip(),
        contacts=payload.contacts,
        website=payload.website,
        country=payload.country,
        segment=payload.segment,
    )
    return _save(crm, updated)
