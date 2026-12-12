from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sdr_core.core.model import (
    CommandRejected,
    Contact,
    CrmState,
    EmailAddress,
    Prospect,
    ProspectId,
    SegmentId,
)
from sdr_core.core.prospecting import (
    DueBlock,
    RecordProspecting,
    RegionCoverage,
    admit_prospecting,
    coverage,
    due_blocks,
    next_region,
    record_prospecting,
    suggest_segment,
)
from sdr_core.core.segments import load_registry
from sdr_core.profile import load_profile

EXAMPLE = Path(__file__).resolve().parents[1] / "profiles/corvino-labs"
PROFILE = load_profile(EXAMPLE)
ITALY, EUROPE, USA = PROFILE.markets
NOW = datetime(2026, 12, 14, 16, tzinfo=PROFILE.calendar.tz)
BLOCK = RecordProspecting("italy", NOW.date(), ITALY.regions[0], (), "Checked the local directory")


@pytest.mark.parametrize("market", PROFILE.markets, ids=lambda m: m.name)
def test_three_cycles_visit_every_region_in_order_even_with_no_results(market):
    state = CrmState()
    now = NOW
    for cycle in range(1, 4):
        for expected in market.regions:
            region = next_region(market, state.prospecting)
            assert region == expected
            payload = replace(BLOCK, market=market.name, day=now.date(), region=region)
            assert not admit_prospecting(PROFILE, state.prospecting, payload, now)
            state, _ = record_prospecting(state, payload, now)
            now += timedelta(days=1)
            while not PROFILE.calendar.is_workday(now.date()):
                now += timedelta(days=1)
        assert all(row.blocks == cycle for row in coverage(market, state.prospecting))


def test_due_uses_local_clock_workdays_and_completed_markets():
    start = NOW.replace(hour=11)
    assert not due_blocks(PROFILE, (), start - timedelta(seconds=1))
    assert due_blocks(PROFILE, (), start.astimezone(tz=UTC)) == (DueBlock("italy", start),)
    state, _ = record_prospecting(CrmState(), BLOCK, start)
    assert [b.market for b in due_blocks(PROFILE, state.prospecting, NOW)] == ["europe", "usa"]
    assert not due_blocks(PROFILE, (), NOW.replace(hour=19))
    assert not due_blocks(PROFILE, (), NOW.replace(day=13))
    assert not due_blocks(PROFILE, (), NOW.replace(day=25))
    assert len(due_blocks(PROFILE, state.prospecting, NOW + timedelta(days=1))) == 3


def test_overrides_require_reason_and_advance_actual_region_only():
    alternate = replace(BLOCK, region=ITALY.regions[1], region_reason=" ")
    assert "region_reason" in admit_prospecting(PROFILE, (), alternate, NOW)[0]
    override = replace(alternate, region_reason="New event in this region")
    assert not admit_prospecting(PROFILE, (), override, NOW)
    state, _ = record_prospecting(CrmState(), override, NOW)
    assert next_region(ITALY, state.prospecting) == ITALY.regions[0]
    assert coverage(ITALY, state.prospecting)[1] == RegionCoverage(
        override.region, NOW.date(), 1, 0
    )
    assert coverage(EUROPE, state.prospecting)[0] == RegionCoverage(EUROPE.regions[0])
    assert "not due" in admit_prospecting(PROFILE, state.prospecting, BLOCK, NOW)[0]


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"market": "unknown"}, "unknown market"),
        ({"market": "usa", "region": USA.regions[0]}, "not due"),
        ({"region": "unknown", "region_reason": "event"}, "unknown region"),
        ({"day": NOW.date() - timedelta(days=1)}, "local date"),
    ],
)
def test_admission_rejects_bad_slot(changes, reason):
    assert (
        reason in admit_prospecting(PROFILE, (), replace(BLOCK, **changes), NOW.replace(hour=11))[0]
    )


def test_block_counts_known_prospects_once_per_day():
    pid = ProspectId("P1")
    prospect = Prospect(pid, "Loft", (Contact(EmailAddress("a@loft.test")),), NOW)
    crm = CrmState({pid: prospect})
    payload = replace(BLOCK, prospect_ids=(pid,))
    state, result = record_prospecting(crm, payload, NOW)
    assert result["prospects"] == 1
    assert coverage(ITALY, state.prospecting)[0].prospects == 1
    assert not crm.prospecting
    with pytest.raises(CommandRejected, match="already recorded"):
        record_prospecting(state, payload, NOW)
    with pytest.raises(CommandRejected, match="already counted"):
        record_prospecting(state, replace(payload, market="usa", region=USA.regions[0]), NOW)
    with pytest.raises(CommandRejected, match="duplicate"):
        record_prospecting(crm, replace(payload, prospect_ids=(pid, pid)), NOW)
    with pytest.raises(CommandRejected, match="unknown"):
        record_prospecting(CrmState(), payload, NOW)
    with pytest.raises(CommandRejected, match="evidence"):
        record_prospecting(crm, replace(payload, evidence=" "), NOW)


def test_suggest_only_open_segments_serving_the_market():
    registry = load_registry(EXAMPLE, PROFILE)
    served = {SegmentId("workspaces"): 3}
    assert suggest_segment(PROFILE, registry, "italy", served, 10) == "restaurants"
    assert suggest_segment(PROFILE, registry, "usa", served, 10) == "workspaces"
    assert suggest_segment(PROFILE, registry, "unknown", served, 10) is None
