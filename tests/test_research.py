import hashlib
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from samples import AT, research

from sdr_core.core.model import (
    CommandRejected,
    Contact,
    CrmState,
    Dossier,
    EmailAddress,
    Prospect,
    ProspectId,
    SegmentId,
    Stage,
)
from sdr_core.core.research import (
    FirstContactRule,
    RecordDossier,
    Tier,
    admit_dossier,
    archive,
    first_step_refusal,
    load_dossier_policy,
    record_dossier,
    score,
    to_research,
)
from sdr_core.core.segments import load_registry
from sdr_core.profile import ProfileError, load_profile

EXAMPLE = Path(__file__).resolve().parents[1] / "profiles/corvino-labs"
POLICY = load_dossier_policy(EXAMPLE)
WITH_SOURCE = 'with_source = { timing = ["later"] }'
REGISTRY = load_registry(EXAMPLE, load_profile(EXAMPLE))
BEST = dict(
    rooms="seen", need="uncovered", timing="now", budget="documented", access="decision_maker"
)
BISTRO = Prospect(
    ProspectId("P-1"),
    "Bistro",
    (Contact(EmailAddress("hi@bistro.example")),),
    AT,
    website="https://www.bistro.example",
    country="IT",
    segment=SegmentId("restaurants"),
    dossier=Dossier(research(), BEST, AT),
)


def refusal(prospect, now=AT):
    return first_step_refusal(POLICY, REGISTRY, prospect, now)


@pytest.mark.parametrize(
    ("changes", "points", "tier"),
    [
        ({}, 10, Tier.A),
        ({"budget": "unknown"}, 8, Tier.A),
        ({"rooms": "unclear", "budget": "unknown", "timing": "unknown"}, 5, Tier.B),
        (
            {"rooms": "unclear", "need": "partial", "budget": "unknown", "timing": "unknown"},
            4,
            Tier.C,
        ),
    ],
)
def test_first_step_thresholds(changes, points, tier):
    """A profile without a first_contact section keeps the thresholds as the whole gate."""
    plain = replace(POLICY, first_contact=FirstContactRule())
    prospect = replace(BISTRO, dossier=Dossier(research(), BEST | changes, AT))
    rating = score(plain, REGISTRY, prospect, prospect.dossier)
    assert (rating.score, rating.tier) == (points, tier)
    expected = "tier C: score 4 below B" if tier == Tier.C else None
    assert first_step_refusal(plain, REGISTRY, prospect, AT) == expected


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"access": "central"}, "centrally"),
        ({"access": "to_verify"}, "unclear"),
        ({"access": "unreachable"}, "reachable"),
        ({"rooms": "none"}, "photos"),
        ({"need": "covered"}, "treatment"),
        ({"need": "obsolete"}, "no valid choice"),
        ({"obsolete": "seen"}, "unknown axis"),
    ],
)
def test_any_exclusion_overrides_an_a_score(changes, reason):
    prospect = replace(BISTRO, dossier=Dossier(research(), BEST | changes, AT))
    rating = score(POLICY, REGISTRY, prospect, prospect.dossier)
    assert rating.score >= POLICY.a_from
    assert rating.tier == Tier.C
    assert reason in refusal(prospect)


def test_gate_rechecks_policy_and_registry():
    assert "no segment" in refusal(replace(BISTRO, segment=None))
    assert "not in the registry" in refusal(replace(BISTRO, segment=SegmentId("missing")))
    assert "off" in refusal(replace(BISTRO, segment=SegmentId("music-schools")))
    assert "country" in refusal(replace(BISTRO, country=None))
    assert "country" in refusal(replace(BISTRO, country="US"))
    internal = research(sources=("https://bistro.example/", "https://press.bistro.example./"))
    prospect = replace(BISTRO, dossier=Dossier(internal, BEST, AT))
    assert "outside" in refusal(prospect)
    assert refusal(replace(prospect, website="otherbistro.example")) is None
    assert refusal(replace(prospect, website=None)) is None
    rooms = replace(POLICY.axes[0], exclude={"seen": "new rule"})
    changed = replace(POLICY, axes=(rooms, *POLICY.axes[1:]))
    assert first_step_refusal(changed, REGISTRY, BISTRO, AT) == "tier C: new rule"


def test_research_age_is_an_exclusive_limit_and_requeues_only_new_contacts():
    later = AT + POLICY.max_age
    assert refusal(BISTRO, later - timedelta(microseconds=1)) is None
    assert "30 days old" in refusal(BISTRO, later)
    assert "future" in refusal(BISTRO, AT - timedelta(seconds=1))
    with pytest.raises(ValueError, match="timezone-aware"):
        refusal(BISTRO, AT.replace(tzinfo=None))
    unstudied = replace(BISTRO, id=ProspectId("P-2"), dossier=None)
    contacted = replace(BISTRO, id=ProspectId("P-3"), stage=Stage.CONTACTED)
    assert "not researched" in refusal(unstudied)
    state = CrmState({p.id: p for p in (unstudied, contacted, BISTRO)})
    assert to_research(POLICY, state, AT) == (unstudied.id,)
    assert to_research(POLICY, state, later) == (BISTRO.id, unstudied.id)


def test_record_dossier_preserves_prior_state_and_separates_policy_from_replay():
    payload = RecordDossier(BISTRO.id, research(), {"old": "yes"})
    assert len(admit_dossier(POLICY, payload, AT.date())) == len(POLICY.axes) + 1
    with pytest.raises(CommandRejected, match="unknown prospect"):
        record_dossier(CrmState(), payload, AT)
    original = CrmState({BISTRO.id: BISTRO})
    state, result = record_dossier(original, payload, AT)
    assert result == {"prospectId": BISTRO.id, "researchedAt": AT.isoformat()}
    assert refusal(original.prospects[BISTRO.id]) is None
    assert "tier C" in refusal(state.prospects[BISTRO.id])


@pytest.mark.parametrize(
    ("original", "invalid", "field"),
    [
        ("max_age_days = 30", "max_age_days = true", "max_age_days"),
        ("b_from = 5", "b_from = 8", "b_from"),
        ("a_from = 8", "bad = 8", "bad"),
        ("seen = 2", "seen = 1", "sum to 10"),
        ("seen = 2", "seen = false", "rooms.points.seen"),
        ("none = 0", "none = -1", "rooms.points.none"),
        ("exclude = { none", "exclude = { typo", "rooms.exclude.typo"),
        ("[axes.rooms]", "[axes.rooms]\nextra = 1", "rooms.extra"),
        ('rooms = ["seen"]', 'lobby = ["seen"]', "first_contact.require.lobby"),
        ('rooms = ["seen"]', 'rooms = ["spotless"]', "first_contact.require.rooms"),
        ('rooms = ["seen"]', "rooms = []", "first_contact.require.rooms"),
        ('rooms = ["seen"]', 'rooms = ["none"]', "also an exclusion"),
        ('need = ["partial", "uncovered"]', 'timing = ["unknown"]', "or a monitor"),
        ("[first_contact]", "[first_contact]\nextra = 1", "first_contact.extra"),
        ('hold_after = ["failed_attempt"]', 'hold_after = ["requalify"]', "hold_after"),
        ('hold_after = ["failed_attempt"]', "hold_after = 1", "hold_after"),
        ("[follow_up]", "[follow_up]\nthreshold = 5", "follow_up.threshold"),
        ('rooms = ["seen"]', 'rooms = ["seen", "seen"]', "first_contact.require.rooms"),
        ('["failed_attempt"]', '["failed_attempt", "failed_attempt"]', "hold_after"),
        (
            'timing = ["unknown"] }\nwith_source = { timing = ["later"] }',
            'timing = ["unknown", "later", "now"] }',
            "first_contact.timing",
        ),
        (WITH_SOURCE, 'with_source = { timing = ["unknown"] }', "first_contact.with_source.timing"),
        (WITH_SOURCE, 'with_source = { timing = ["soon"] }', "first_contact.with_source.timing"),
        (WITH_SOURCE, 'with_source = { access = ["central"] }', "with_source.access"),
        (WITH_SOURCE, 'with_source = { rooms = ["unclear"] }', "with_source.rooms"),
        ("[follow_up]", '[follow_up]\nrequire = { rooms = ["unclear"] }', "follow_up.rooms"),
        ("search_first = []", 'search_first = ["timing"]', "first_contact.search_first"),
        ("search_first = []", 'search_first = "access"', "first_contact.search_first"),
        (
            "search_first = []",
            'search_first = ["access", "access"]',
            "first_contact.search_first",
        ),
    ],
)
def test_invalid_policy(tmp_path, original, invalid, field):
    config = (EXAMPLE / "dossier.toml").read_text()
    (tmp_path / "dossier.toml").write_text(config.replace(original, invalid))
    with pytest.raises(ProfileError, match=field):
        load_dossier_policy(tmp_path)


def test_archive_reuses_content_and_publishes_sorted_snapshots(tmp_path):
    def entry(p):
        return p, score(POLICY, REGISTRY, p, p.dossier)

    other = replace(BISTRO, id=ProspectId("P-2"))
    index = archive(tmp_path, [entry(other), entry(BISTRO)])
    before = index.read_bytes()
    first, second = json.loads(before)["dossiers"]
    assert [first["id"], second["id"]] == [BISTRO.id, other.id]
    content = tmp_path / first["file"]
    assert content.stem == first["sha256"] == hashlib.sha256(content.read_bytes()).hexdigest()
    assert json.loads(content.read_bytes())["dossier"]["choices"] == BEST
    inode = content.stat().st_ino
    archive(tmp_path, [entry(BISTRO), entry(other)])
    assert index.read_bytes() == before
    assert content.stat().st_ino == inode
    assert list(content.parent.iterdir()) == [content]
    updated = replace(BISTRO, dossier=replace(BISTRO.dossier, at=AT + timedelta(days=1)))
    archive(tmp_path, [entry(updated)])
    assert len(list(content.parent.iterdir())) == 2
    assert json.loads(index.read_bytes())["dossiers"][0]["sha256"] != first["sha256"]
