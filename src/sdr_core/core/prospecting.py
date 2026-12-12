"""Plan searches in local market slots and record completed blocks for replay."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime

from sdr_core.core.codec import JsonObject
from sdr_core.core.model import CommandRejected, CrmState, ProspectId, ProspectingBlock, SegmentId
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


def due_blocks(
    profile: Profile, blocks: Sequence[ProspectingBlock], now: datetime
) -> tuple[DueBlock, ...]:
    if not profile.calendar.in_send_window(now):
        return ()
    local = now.astimezone(profile.calendar.tz)
    done = {b.market for b in blocks if b.day == local.date()}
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
    if payload.region not in market.regions:
        errors.append(f"unknown region {payload.region!r} for {market.name!r}")
    elif (
        payload.region != next_region(market, blocks) and not (payload.region_reason or "").strip()
    ):
        errors.append("region_reason is required to override the suggested region")
    return errors


def record_prospecting(
    crm: CrmState, payload: RecordProspecting, at: datetime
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
        if block.market == payload.market:
            raise CommandRejected(f"block already recorded for {payload.market} on {payload.day}")
        if counted := ids.intersection(block.prospect_ids):
            raise CommandRejected(f"prospect {min(counted)} already counted on {payload.day}")
    completed = ProspectingBlock(
        payload.market,
        payload.day,
        payload.region,
        payload.prospect_ids,
        payload.evidence,
        at,
        payload.region_reason,
    )
    return replace(crm, prospecting=(*crm.prospecting, completed)), {
        "market": payload.market,
        "day": payload.day.isoformat(),
        "region": payload.region,
        "prospects": len(ids),
    }
