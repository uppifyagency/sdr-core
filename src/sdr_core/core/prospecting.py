"""Plan searches in local market slots and record completed blocks for replay."""

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime

from sdr_core.core.candidates import Candidate
from sdr_core.core.codec import JsonObject
from sdr_core.core.model import (
    CheckOutcome,
    CommandRejected,
    ContactCheck,
    ContactCheckId,
    CrmState,
    ExtraAttempt,
    Outcome,
    ProspectId,
    ProspectingBlock,
    RequestId,
    SegmentId,
    SourceKey,
)
from sdr_core.core.segments import Registry, pick
from sdr_core.profile.schema import Market, Profile


@dataclass(frozen=True)
class DueBlock:
    market: str
    scheduled_at: datetime


@dataclass(frozen=True)
class RegionCoverage:
    region: str
    last_searched: date | None = None
    blocks: int = 0
    prospects: int = 0


@dataclass(frozen=True)
class RecordProspecting:
    market: str
    day: date
    region: str
    prospect_ids: tuple[ProspectId, ...]
    evidence: str
    region_reason: str | None = None
    # Set when an external source collected the candidates of this block.
    request_id: RequestId | None = None
    screening: Mapping[Outcome, int] = field(default_factory=dict)
    contact_checks: tuple[Candidate, ...] = ()
    extra_id: RequestId | None = None


@dataclass(frozen=True)
class CloseContactCheck:
    check_id: ContactCheckId
    outcome: CheckOutcome


def due_blocks(
    profile: Profile, blocks: Sequence[ProspectingBlock], now: datetime
) -> tuple[DueBlock, ...]:
    if not profile.calendar.in_send_window(now):
        return ()
    local = now.astimezone(profile.calendar.tz)
    done = {b.market for b in blocks if b.day == local.date() and not b.extra}
    return tuple(
        DueBlock(m.name, datetime.combine(local.date(), m.prospecting_at, profile.calendar.tz))
        for m in profile.markets
        if m.name not in done and m.prospecting_at <= local.time()
    )


def coverage(market: Market, blocks: Sequence[ProspectingBlock]) -> tuple[RegionCoverage, ...]:
    """Count even searches with no leads. Ignore regions removed from the profile."""
    rows = {region: RegionCoverage(region) for region in market.regions}
    for block in blocks:
        if block.market == market.name and block.region in rows:
            row = rows[block.region]
            rows[block.region] = RegionCoverage(
                row.region,
                max(row.last_searched or date.min, block.day),
                row.blocks + 1,
                row.prospects + len(block.prospect_ids),
            )
    return tuple(rows.values())


def next_region(market: Market, blocks: Sequence[ProspectingBlock]) -> str:
    """Never searched first, then oldest search, fewest prospects, then profile order."""
    return min(
        coverage(market, blocks),
        key=lambda r: (r.last_searched is not None, r.last_searched or date.min, r.prospects),
    ).region


def extra_room(profile, blocks, day, added):
    policy = profile.extra_search
    if not policy:
        return 0
    today = [b for b in blocks if b.day == day]
    extras = [b for b in today if b.extra]
    if len(extras) >= policy.empty_limit and not any(
        b.prospect_ids for b in extras[-policy.empty_limit :]
    ):
        return 0
    return max(0, policy.daily_target - added)


def extra_slot(profile, registry, blocks, day, counts, cap, added):
    room = extra_room(profile, blocks, day, added)
    if not room:
        return None
    names = profile.extra_search.markets
    today = [b for b in blocks if b.day == day]
    last = next((b.market for b in reversed(today) if b.extra and b.market in names), None)
    start = names.index(last) + 1 if last else 0
    markets = {m.name: m for m in profile.markets}
    for name in names[start:] + names[:start]:
        market = markets[name]
        segment = suggest_segment(profile, registry, name, counts, cap)
        used = {b.region for b in today if b.market == name}
        if not any(b.market == name and not b.extra for b in today):
            used.add(next_region(market, blocks))
        regions = tuple(r for r in market.regions if r not in used)
        if regions and segment:
            return dict(
                market=name,
                nextRegion=next_region(replace(market, regions=regions), blocks),
                segment=segment,
                room=room,
                reason="extra",
            )
    return None


def pending_extra(crm, payload, at):
    profile = crm.operations.profile
    day = profile.calendar.local_date(at)
    latest = next((b for b in reversed(crm.prospecting) if b.extra and b.day == day), None)
    if (
        not latest
        or latest.extra.id != payload.extra_id
        or latest.request_id
        or latest.at > at
        or not profile.calendar.in_send_window(at)
        or (latest.market, latest.region, day) != (payload.market, payload.region, payload.day)
    ):
        raise CommandRejected("inactive extra search")
    added = sum(profile.calendar.local_date(p.created_at) == day for p in crm.prospects.values())
    room = extra_room(profile, [b for b in crm.prospecting if b is not latest], day, added)
    if not room or len(payload.prospect_ids) > room:
        raise CommandRejected("extra daily limit")
    return latest.extra, room


def start_extra(crm: CrmState, attempt: ExtraAttempt, at: datetime):
    day = crm.operations.profile.calendar.local_date(at)
    block = ProspectingBlock(
        attempt.market, day, attempt.region, (), "Extra web search started", at, extra=attempt
    )
    return replace(crm, prospecting=(*crm.prospecting, block)), {"extraId": attempt.id}


def suggest_segment(
    profile: Profile,
    registry: Registry,
    market_name: str,
    served: Mapping[SegmentId, int],
    cap: int,
) -> SegmentId | None:
    market = next((m for m in profile.markets if m.name == market_name), None)
    if market is None:
        return None
    countries = set(market.countries)
    candidates = [
        s for s in registry.open_ids() if countries.intersection(registry.segments[s].countries)
    ]
    return pick(registry, served, candidates, cap)


def admit_prospecting(
    profile: Profile, blocks: Sequence[ProspectingBlock], payload: RecordProspecting, now: datetime
) -> list[str]:
    """Check current policy before logging. Replay only needs the facts in the command."""
    market = next((m for m in profile.markets if m.name == payload.market), None)
    if market is None:
        return [f"unknown market {payload.market!r}"]
    errors = []
    if payload.day != profile.calendar.local_date(now):
        errors.append("day must be today's local date")
    if not any(slot.market == market.name for slot in due_blocks(profile, blocks, now)):
        errors.append(f"market {market.name!r} is not due")
    if any(
        b.extra
        and b.day == payload.day
        and b.market == payload.market
        and b.region == payload.region
        for b in blocks
    ):
        errors.append("region reserved by extra search")
    if payload.region not in market.regions:
        errors.append(f"unknown region {payload.region!r} for {market.name!r}")
    elif (
        payload.region != next_region(market, blocks) and not (payload.region_reason or "").strip()
    ):
        errors.append("region_reason is required to override the suggested region")
    return errors


def record_prospecting(
    crm: CrmState,
    payload: RecordProspecting,
    at: datetime,
    *,
    partial: bool = False,
    extra: ExtraAttempt | None = None,
) -> tuple[CrmState, JsonObject]:
    if not payload.evidence.strip():
        raise CommandRejected("search evidence must not be blank")
    ids = set(payload.prospect_ids)
    if len(ids) != len(payload.prospect_ids):
        raise CommandRejected("duplicate prospect in block")
    if unknown := ids.difference(crm.prospects):
        raise CommandRejected(f"unknown prospect {min(unknown)}")
    for block in crm.prospecting:
        if block.day != payload.day:
            continue
        if block.market == payload.market and not block.extra and not extra:
            raise CommandRejected(f"block already recorded for {payload.market} on {payload.day}")
        if counted := ids.intersection(block.prospect_ids):
            raise CommandRejected(f"prospect {min(counted)} already counted on {payload.day}")
    checks = _contact_checks(crm, payload, at)
    completed = ProspectingBlock(
        payload.market,
        payload.day,
        payload.region,
        payload.prospect_ids,
        payload.evidence,
        at,
        payload.region_reason,
        payload.request_id,
        payload.screening,
        extra,
    )
    result: JsonObject = {
        "market": payload.market,
        "day": payload.day.isoformat(),
        "region": payload.region,
        "prospects": len(ids),
    }
    if payload.request_id is not None:
        result["contactChecks"] = len(payload.contact_checks)
    if partial:
        return replace(crm, contact_checks=checks), result | {"partial": True}
    blocks = (*crm.prospecting, completed)
    if extra:
        blocks = tuple(completed if b.extra == extra else b for b in crm.prospecting)
        result["extraId"] = extra.id
    return replace(crm, prospecting=blocks, contact_checks=checks), result


def contact_check_id(request_id: RequestId, key: SourceKey) -> ContactCheckId:
    digest = hashlib.sha256(f"{request_id}|{key}".encode()).hexdigest()[:12].upper()
    return ContactCheckId("V-" + digest)


def _contact_checks(
    crm: CrmState, payload: RecordProspecting, at: datetime
) -> Mapping[ContactCheckId, ContactCheck]:
    """Check the counts of a source block and open its contact checks. A block may close
    with no candidate at all."""
    counts = payload.screening
    if payload.request_id is None:
        if counts or payload.contact_checks:
            raise CommandRejected("screening counts and contact checks need a request_id")
        return crm.contact_checks
    if any(count < 1 for count in counts.values()):
        raise CommandRejected("screening counts must be positive: leave out an empty outcome")
    if counts.get(Outcome.ADMITTED, 0) != len(payload.prospect_ids):
        raise CommandRejected("admitted count must equal the prospects of the block")
    if counts.get(Outcome.VERIFY_CONTACT, 0) != len(payload.contact_checks):
        raise CommandRejected("verify_contact count must equal the contact checks of the block")
    checks = dict(crm.contact_checks)
    for candidate in payload.contact_checks:
        check_id = contact_check_id(payload.request_id, candidate.key)
        fields = (candidate.name, candidate.website, candidate.city, candidate.country)
        if not all((value or "").strip() for value in fields):
            raise CommandRejected(
                f"contact check {candidate.key} lacks name, site, city or country"
            )
        checks.setdefault(
            check_id,
            ContactCheck(
                check_id,
                payload.request_id,
                candidate.key,
                candidate.name,
                candidate.website,
                candidate.city,
                candidate.country,
                candidate.emails,
                candidate.contact_status,
                at,
            ),
        )
    if len(checks) != len(crm.contact_checks) + len(payload.contact_checks):
        raise CommandRejected("contact check already recorded for this request")
    return checks


def pending_contact_checks(crm: CrmState) -> tuple[ContactCheck, ...]:
    """Open checks, oldest first. They outlive the block that opened them."""
    return tuple(
        sorted(
            (check for check in crm.contact_checks.values() if check.closed_at is None),
            key=lambda check: (check.opened_at, check.id),
        )
    )


def close_contact_check(
    crm: CrmState, payload: CloseContactCheck, at: datetime
) -> tuple[CrmState, JsonObject]:
    """Record what the operator found. A recovered company is added separately with
    add_prospect: closing a check never creates a prospect."""
    check = crm.contact_checks.get(payload.check_id)
    if check is None:
        raise CommandRejected(f"no contact check {payload.check_id}")
    if check.closed_at is not None:
        raise CommandRejected(f"contact check {check.id} was already closed at {check.closed_at}")
    closed = replace(check, closed_at=at, outcome=payload.outcome)
    return replace(crm, contact_checks={**crm.contact_checks, check.id: closed}), {
        "checkId": check.id,
        "outcome": payload.outcome.value,
    }
