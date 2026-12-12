import json
import random
import shutil
from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest

from sdr_core.core.model import SegmentId
from sdr_core.core.segments import (
    Registry,
    Segment,
    SegmentStatus,
    allocate,
    load_registry,
    pick,
)
from sdr_core.profile import ProfileError, load_profile

EXAMPLE = Path(__file__).resolve().parents[1] / "profiles/corvino-labs"
PROFILE = load_profile(EXAMPLE)


def segment(name, quota, status=SegmentStatus.ACTIVE, countries=("IT",)):
    return Segment(
        id=SegmentId(name),
        name=name,
        description="d",
        status=status,
        quota=Decimal(quota),
        countries=countries,
        languages=("en",),
        service="s",
        roles=("owner",),
        signals=("x",),
        sources=("y",),
        disqualifiers=(),
        proofs=("p",),
    )


def registry(*segments):
    return Registry({s.id: s for s in segments}, {})


@pytest.fixture
def profile_dir(tmp_path):
    target = tmp_path / "profile"
    shutil.copytree(EXAMPLE, target)
    return target


def edit(path, change):
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


def issues(profile_dir):
    with pytest.raises(ProfileError) as error:
        load_registry(profile_dir, PROFILE)
    return [str(issue) for issue in error.value.issues]


def test_example_registry_loads_with_exact_quotas():
    loaded = load_registry(EXAMPLE, PROFILE)
    assert loaded.open_ids() == ("restaurants", "workspaces")
    assert loaded.segments["restaurants"].quota == Decimal("0.6")
    assert loaded.segments["music-schools"].status is SegmentStatus.OFF
    assert loaded.proofs["spazio-fornace"].for_ == "coworking spaces and open-plan offices"
    assert loaded.closed_reason(SegmentId("music-schools")) == "segment 'music-schools' is off"
    assert loaded.closed_reason(SegmentId("nope")) == "segment 'nope' is not in the registry"
    assert loaded.closed_reason(SegmentId("restaurants")) is None


@pytest.mark.parametrize(
    ("file", "change", "expected"),
    [
        ("restaurants", lambda d: d.update(quota=0.5), "segments/: quota: the quotas of open"),
        (
            "restaurants",
            lambda d: d.update(quota=True),
            "restaurants.json: quota: must be a number",
        ),
        ("restaurants", lambda d: d.update(quota=1.5), "restaurants.json: quota: must be a number"),
        ("restaurants", lambda d: d.update(colour="red"), "restaurants.json: colour: unknown key"),
        ("restaurants", lambda d: d.pop("roles"), "restaurants.json: roles: missing required key"),
        ("restaurants", lambda d: d.update(id="other"), "restaurants.json: id: must equal"),
        ("restaurants", lambda d: d.update(status="on"), "restaurants.json: status: must be one"),
        ("restaurants", lambda d: d.update(signals=[]), "restaurants.json: signals: must not be"),
        ("restaurants", lambda d: d.update(service=" "), "restaurants.json: service: must not be"),
        (
            "restaurants",
            lambda d: d.update(languages=["ita"]),
            "restaurants.json: languages: 'ita'",
        ),
        ("restaurants", lambda d: d.update(countries=["JP"]), "restaurants.json: countries: JP is"),
        ("restaurants", lambda d: d.update(proofs=["nope"]), "proofs: 'nope' is not in proofs"),
        (
            "restaurants",
            lambda d: d.update(proofs=["osteria-lanterna-blu", "osteria-lanterna-blu"]),
            "restaurants.json: proofs: must not repeat",
        ),
        ("music-schools", lambda d: d.update(status="pilot"), "music-schools.json: quota: must be"),
        ("workspaces", lambda d: d.update(status="off"), "segments/: quota"),
    ],
)
def test_segment_mistakes_name_file_and_field(profile_dir, file, change, expected):
    edit(profile_dir / f"segments/{file}.json", change)
    assert any(expected in line for line in issues(profile_dir)), issues(profile_dir)


def test_quota_issue_lists_each_open_quota_and_the_sum(profile_dir):
    edit(profile_dir / "segments/workspaces.json", lambda d: d.update(quota=0.3))
    assert issues(profile_dir) == [
        "segments/: quota: the quotas of open segments must sum to 1, got 0.9 "
        "(restaurants 0.6, workspaces 0.3)"
    ]


def test_every_issue_is_collected(profile_dir):
    edit(profile_dir / "segments/restaurants.json", lambda d: d.update(quota=2, colour="red"))
    edit(profile_dir / "segments/workspaces.json", lambda d: d.update(countries=["JP"]))
    found = issues(profile_dir)
    assert len(found) == 3, found


def test_proof_mistakes(profile_dir):
    path = profile_dir / "proofs.json"
    edit(path, lambda d: d[0].update(excluded_for=["nope"]))
    assert issues(profile_dir) == [
        "proofs.json: [0]: excluded_for: unknown segment 'nope': no segments/nope.json"
    ]
    edit(path, lambda d: d[0].update(excluded_for=["restaurants"]))
    assert issues(profile_dir) == [
        "segments/restaurants.json: proofs: 'osteria-lanterna-blu' is excluded for this segment"
    ]
    edit(path, lambda d: d.append(d[1]))
    assert "proofs.json: [3]: id: duplicate proof id 'spazio-fornace'" in issues(profile_dir)
    edit(path, lambda d: d[0].update(url="http://plain.example"))
    assert "proofs.json: [0]: url: must be an https:// URL" in issues(profile_dir)


@pytest.mark.parametrize(
    "content", ["null", "{not json", "[" * 100_000 + "]" * 100_000, "\xff\xfe", "[]"]
)
def test_unreadable_files_are_issues_not_tracebacks(profile_dir, content):
    (profile_dir / "segments/restaurants.json").write_bytes(content.encode("latin-1"))
    assert any(line.startswith("segments/restaurants.json") for line in issues(profile_dir))


def test_no_segment_files(profile_dir):
    shutil.rmtree(profile_dir / "segments")
    assert "segments/: no segment file found" in issues(profile_dir)


# pick and allocate


def test_pick_follows_the_quotas_within_one_slot():
    two = registry(segment("big", "0.75"), segment("small", "0.25"))
    counts = Counter()
    for n in range(1, 51):
        counts[pick(two, counts, {"big", "small"}, 50)] += 1
        assert abs(counts["big"] - Decimal("0.75") * n) <= 1, n
        assert abs(counts["small"] - Decimal("0.25") * n) <= 1, n


def test_quotas_are_normalized_among_candidates():
    two = registry(segment("big", "0.75"), segment("small", "0.25"))
    assert pick(two, Counter(big=9), {"big"}, 40) == "big"
    assert pick(two, Counter(), set(), 40) is None
    assert pick(two, Counter(), {"unknown"}, 40) is None


def test_ties_go_to_the_higher_quota_then_the_id():
    assert (
        pick(registry(segment("small", "0.25"), segment("big", "0.75")), {}, {"big", "small"}, 9)
        == "big"
    )
    assert pick(registry(segment("b", "0.5"), segment("a", "0.5")), {}, {"a", "b"}, 9) == "a"


def test_a_pilot_stops_at_its_ceiling_and_an_off_segment_never_plays():
    two = registry(
        segment("pilot", "0.1", SegmentStatus.PILOT), segment("off", "0.9", SegmentStatus.OFF)
    )
    assert pick(two, Counter(pilot=1), {"pilot", "off"}, 10) is None
    assert pick(two, Counter(pilot=1), {"pilot", "off"}, 11) == "pilot"


@pytest.mark.parametrize(
    ("quotas", "slots", "expected"),
    [
        (("0.6", "0.4"), 10, {"a": 6, "b": 4}),
        (("0.6", "0.4"), 5, {"a": 3, "b": 2}),
        (("0.5", "0.5"), 3, {"a": 2, "b": 1}),
        (("0.5", "0.5"), 0, {}),
    ],
)
def test_allocate(quotas, slots, expected):
    two = registry(segment("a", quotas[0]), segment("b", quotas[1]))
    assert allocate(two, slots, ["a", "b"]) == expected


def test_allocate_is_deterministic_across_runs_and_input_order():
    three = registry(segment("a", "0.5"), segment("b", "0.3"), segment("c", "0.2"))
    ids = ["a", "b", "c"]
    first = allocate(three, 17, ids)
    rng = random.Random(7)
    for _ in range(100):
        rng.shuffle(ids)
        assert allocate(three, 17, list(ids)) == first


def test_allocate_stops_when_only_a_capped_pilot_is_left():
    one = registry(segment("pilot", "0.2", SegmentStatus.PILOT))
    assert allocate(one, 10, ["pilot"]) == {"pilot": 2}


def test_duplicate_candidates_do_not_change_shares():
    two = registry(segment("a", "0.6"), segment("b", "0.4"))
    assert allocate(two, 10, ["a", "a", "b"]) == {"a": 6, "b": 4}


def test_quota_sum_is_exact_beyond_default_decimal_precision(profile_dir):
    path = profile_dir / "segments/restaurants.json"
    path.write_text(path.read_text().replace("0.6", "0.600000000000000000000000000001"))
    assert "must sum to 1" in issues(profile_dir)[0]
