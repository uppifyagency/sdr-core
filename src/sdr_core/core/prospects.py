"""Prospect commands."""

import hashlib
from dataclasses import dataclass, replace
from datetime import datetime

from sdr_core.core.codec import JsonObject
from sdr_core.core.inbound import bounced
from sdr_core.core.model import (
    OPEN,
    CommandRejected,
    Contact,
    CrmState,
    Prospect,
    ProspectId,
    SegmentId,
    SequenceStep,
    SourceKey,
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
    city: str | None = None
    source_key: SourceKey | None = None  # the key an external prospect source gave the company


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
        if prospect.source_key is not None and other.source_key == prospect.source_key:
            raise CommandRejected(
                f"source key {prospect.source_key} already belongs to prospect {other.id}"
            )
        for contact in other.contacts:
            if contact.email in emails:
                raise CommandRejected(f"{contact.email} already belongs to prospect {other.id}")
    return replace(crm, prospects={**crm.prospects, prospect.id: prospect}), {
        "prospectId": str(prospect.id),
        "stage": prospect.stage.value,
    }


def prospect_id_for(first: str) -> ProspectId:
    """The id of a new prospect comes from its first contact address."""
    return ProspectId("P-" + hashlib.sha256(first.encode()).hexdigest()[:12].upper())


def admit_prospect(crm: CrmState, payload: AddProspect, at: datetime) -> None:
    """A new prospect of a segment must be in a country that segment serves. Countries are
    ISO 3166-1 alpha-2 codes: a country name is refused, never translated.

    This runs when a command is first accepted, never on replay: a ledger written before
    the rule, or under other rules, still rebuilds."""
    if crm.operations is None or payload.segment is None:
        return
    segment = crm.operations.registry.segments.get(payload.segment)
    if segment is None:
        raise CommandRejected(f"unknown segment {payload.segment!r}")
    if payload.country not in segment.countries:
        raise CommandRejected(
            f"country {payload.country!r} is outside the markets of segment {segment.id!r} "
            f"({', '.join(segment.countries)})"
        )


def add_prospect(crm: CrmState, payload: AddProspect, at: datetime) -> tuple[CrmState, JsonObject]:
    if not payload.contacts:
        raise CommandRejected("a prospect needs at least one contact")
    first = payload.contacts[0].email
    prospect_id = prospect_id_for(first)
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
        city=payload.city,
        source_key=payload.source_key,
    )
    return _save(crm, prospect)


def admit_edit(crm: CrmState, payload: EditProspect, at: datetime) -> None:
    """An edit that changes segment or country meets the same rule as a new prospect.
    Corrections to a record that predates the rule stay possible."""
    current = crm.prospects.get(payload.prospect_id)
    if current and (payload.segment, payload.country) != (current.segment, current.country):
        admit_prospect(crm, payload, at)
    if (
        crm.operations
        and current
        and (payload.contacts, payload.website)
        != (
            current.contacts,
            current.website,
        )
    ):
        # A message set aside holds a prospect by its contacts and website. Changing them
        # would release it before a person read the message.
        from sdr_core.core import activity
        from sdr_core.core.inbound import SET_ASIDE

        if (
            any(
                c.evidence == SET_ASIDE and k not in crm.reviewed
                for k, c in crm.classifications.items()
            )
            and payload.prospect_id in activity.index(crm, activity.bound(crm)).set_aside_held
        ):
            raise CommandRejected("a message set aside holds this prospect: close it first")


def unreached(crm: CrmState, prospect: Prospect) -> set[str]:
    """The addresses we wrote to, when every one of them bounced and nobody has answered."""
    if prospect.stage is not Stage.CONTACTED or prospect.id in crm.deals:
        return set()
    written = {
        item.to
        for item in crm.outbox.values()
        if item.prospect_id == prospect.id
        and isinstance(item.purpose, SequenceStep)
        and (item.receipt or item.status in OPEN)
    }
    return written if all(bounced(crm, address) for address in written) else set()


def edit_prospect(
    crm: CrmState, payload: EditProspect, at: datetime
) -> tuple[CrmState, JsonObject]:
    current = crm.prospects.get(payload.prospect_id)
    if current is None:
        raise CommandRejected(f"unknown prospect {payload.prospect_id}")
    if payload.source_key not in (None, current.source_key):
        raise CommandRejected("the source key of a prospect cannot change")
    updated = replace(
        current,
        name=payload.name.strip(),
        contacts=payload.contacts,
        website=payload.website,
        country=payload.country,
        segment=payload.segment,
        city=payload.city if payload.city is not None else current.city,
    )
    lost = unreached(crm, current)
    if lost and lost.isdisjoint(contact.email for contact in payload.contacts):
        # The old address is dead, so the new one gets a first contact of its own.
        updated = replace(updated, stage=Stage.TO_CONTACT)
    return _save(crm, updated)


@dataclass(frozen=True)
class ClassifyProspect:
    prospect_id: ProspectId
    segment: SegmentId
    evidence: str


def classify_prospect(crm: CrmState, payload: ClassifyProspect, at: datetime):
    prospect = crm.prospects.get(payload.prospect_id)
    if not prospect or not prospect.source_key or prospect.segment is not None:
        raise CommandRejected("expected an unclassified source prospect")
    if not 1 <= len(payload.evidence.strip()) <= 1500:
        raise CommandRejected("classification requires evidence")
    if not crm.operations or crm.operations.registry.closed_reason(payload.segment):
        raise CommandRejected("classification requires an open segment")
    if prospect.country not in crm.operations.registry.segments[payload.segment].countries:
        raise CommandRejected("country outside segment")
    return _save(crm, replace(prospect, segment=payload.segment))
