"""The day of the occasion: the dossier names it, the queue studies the company again before it."""

from datetime import date, timedelta

import pytest
from samples import research
from test_qualification import SALES, configured, queue, rules
from test_sequence import CHOICES
from test_sequence_integration import START

from sdr_core.core.codec import encode
from sdr_core.core.model import CommandRejected
from sdr_core.core.research import parse_dossier_policy
from sdr_core.profile import ProfileError

DAY = date(2027, 2, 1)  # START, a Monday
OCCASION = {"axis": "timing", "upcoming": ["later"], "current": ["now"]}
DATED = rules(lambda d: d.update(occasion=OCCASION))
PLAIN = rules(lambda d: d.pop("occasion", None))


def day(n):
    return (DAY + timedelta(days=n)).isoformat()


def at(n):
    return f"{day(n)} 10:00"


def record(flow, pid, when=START, *, sources=(), **choices):
    found = research(sources=research().sources + tuple(sources))
    payload = dict(prospectId=pid, research=encode(found), choices=CHOICES | choices)
    if "occasionDate" in choices:
        payload["occasionDate"] = choices.pop("occasionDate")
        payload["choices"] = CHOICES | choices
    if sources:
        payload["levelSources"] = {"timing": sources[0]}
    return flow.run("record_dossier", payload, when)


def later(n, **changes):
    return dict(timing="later", occasionDate=day(n), **changes)


def flow_with(*prospects, profile=DATED):
    flow = configured(profile)
    ids = []
    for n, (when, choices) in enumerate(prospects):
        pid = flow.prospect(f"buyer@company{n}.example")
        record(flow, pid, when, **choices)
        ids.append(pid)
    return flow, ids


def refused(choices, when=START, match="occasionDate"):
    flow, _ = flow_with()
    pid = flow.prospect("buyer@acme.example")
    with pytest.raises(CommandRejected, match=match):
        record(flow, pid, when, **choices)


def test_an_upcoming_level_requires_the_day_of_its_occasion():
    refused(dict(timing="later"), match="occasionDate.*first likely day")
    flow, (pid,) = flow_with((START, later(120)))
    assert flow.crm.prospects[pid].dossier.occasion_date == DAY + timedelta(days=120)


def test_a_current_level_may_name_it_and_any_other_level_may_not():
    flow, (bare, dated) = flow_with((START, {}), (START, dict(timing="now", occasionDate=day(0))))
    assert flow.crm.prospects[bare].dossier.occasion_date is None
    assert flow.crm.prospects[dated].dossier.occasion_date == DAY
    refused(dict(timing="unknown", occasionDate=day(120)), match="leave occasionDate out")


@pytest.mark.parametrize("value", ["15/04/2027", "2027-13-01", "2027-4-15", "2027-W15-1", ""])
def test_a_malformed_day_is_refused(value):
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        refused(dict(timing="later", occasionDate=value))


@pytest.mark.parametrize("level", ["now", "later"])
def test_a_past_occasion_is_refused(level):
    refused(dict(timing=level, occasionDate=day(-1)), match="passed.*next occasion")


@pytest.mark.parametrize("days", [0, 30, 90])
def test_an_upcoming_occasion_inside_the_window_is_current(days):
    refused(later(days), match=f"{days} days away.*now")


def test_the_window_is_a_profile_choice_with_ninety_days_by_default():
    assert DATED.dossier.occasion.window_days == 90
    flow, _ = flow_with((START, later(91)))
    short = rules(lambda d: d.update(occasion=OCCASION | {"window_days": 30}))
    flow, _ = flow_with((START, later(31)), profile=short)
    with pytest.raises(CommandRejected, match="30 days away"):
        record(flow, flow.prospect("buyer@acme.example"), **later(30))


def test_a_page_that_already_sells_keeps_a_near_occasion_upcoming():
    flow, _ = flow_with()
    pid = flow.prospect("buyer@acme.example")
    record(flow, pid, sources=(SALES,), **later(20))
    flow.sync(START)
    data = queue(flow, START)
    assert [r["prospectId"] for r in data["newContacts"]] == [pid] and data["toResearch"] == []


def test_without_the_section_no_dossier_names_an_occasion():
    flow, _ = flow_with(profile=PLAIN)
    with pytest.raises(CommandRejected, match="no occasion"):
        record(flow, flow.prospect("buyer@acme.example"), **later(120))


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"axis": "weather"}, "occasion.axis"),
        ({"upcoming": ["soon"]}, "occasion.upcoming"),
        ({"upcoming": []}, "occasion.upcoming"),
        ({"current": ["later"]}, "occasion.current"),
        ({"window_days": 0}, "occasion.window_days"),
        ({"window_days": True}, "occasion.window_days"),
        ({"extra": 1}, "occasion.extra"),
    ],
)
def test_the_section_is_checked_when_the_profile_loads(change, field):
    import json

    data = json.loads(DATED.document)["dossier"]
    data["occasion"] = OCCASION | change
    with pytest.raises(ProfileError, match=field):
        parse_dossier_policy(data)


def researching(flow, n):
    data = queue(flow, at(n))
    return [(r["prospectId"], r.get("resume")) for r in data["toResearch"]], data


def test_it_comes_back_when_the_window_opens_and_not_before():
    flow, (pid,) = flow_with((START, later(115)))
    rows, data = researching(flow, 24)
    assert (rows, data["deferred"]["firstContact"]["counts"]) == ([], {"monitor": 1})
    rows, data = researching(flow, 25)
    assert rows == [(pid, "occasion_near")]
    assert data["toResearch"][0]["occasionDate"] == day(115)


def test_a_distant_occasion_waits_for_the_dossier_to_expire():
    flow, (pid,) = flow_with((START, later(200)))
    assert researching(flow, 29)[0] == []
    assert researching(flow, 30)[0] == [(pid, None)]


def test_it_comes_back_once():
    flow, (pid,) = flow_with((START, later(115)))
    assert researching(flow, 25)[0] == [(pid, "occasion_near")]
    with pytest.raises(CommandRejected, match="90 days away"):
        record(flow, pid, at(25), **later(115))
    record(flow, pid, at(25), timing="now", occasionDate=day(115))
    for n in (25, 26, 52):
        assert researching(flow, n)[0] == [], n


def undated(*changes):
    """Dossiers saved before the profile named an occasion, then the profile adopts it."""
    flow, ids = flow_with(*((START, dict(timing="later") | c) for c in changes), profile=PLAIN)
    flow.run("configure_operations", encode(DATED), START)
    return flow, ids


def test_a_dossier_saved_without_the_day_comes_back_once_from_the_next_day():
    flow, (pid,) = undated({})
    rows, data = researching(flow, 0)
    assert (rows, data["deferred"]["firstContact"]["counts"]) == ([], {"occasion_undated": 1})
    assert researching(flow, 1)[0] == [(pid, "occasion_undated")]
    record(flow, pid, at(1), **later(300))
    for n in (2, 29):
        rows, data = researching(flow, n)
        assert (rows, data["deferred"]["firstContact"]["counts"]) == ([], {"monitor": 1}), n


def test_an_unknown_occasion_stays_put():
    flow, _ = flow_with((START, dict(timing="unknown")))
    for n in (1, 29):
        rows, data = researching(flow, n)
        assert (rows, data["deferred"]["firstContact"]["counts"]) == ([], {"monitor": 1}), n


def test_a_parked_or_excluded_company_does_not_come_back():
    flow, ids = undated({}, {"access": "central"})
    ids.append(flow.prospect("buyer@more.example"))
    record(flow, ids[-1], **later(100))
    for pid in (ids[0], ids[2]):
        flow.run("park", dict(prospectId=pid, reason="No hook.", until=day(26)), START)
    assert researching(flow, 12)[0] == []


def test_a_tier_c_company_does_not_come_back():
    strict = rules(lambda d: d.update(b_from=7, occasion=OCCASION))
    flow, _ = flow_with((START, later(100, budget="unknown", need="partial")), profile=strict)
    rows, data = researching(flow, 12)
    assert (rows, data["deferred"]["firstContact"]["counts"]) == ([], {"monitor": 1})


def test_resumed_companies_come_first_in_their_segment_nearest_occasion_first():
    flow = configured(PLAIN)
    old, plain = flow.prospect("a@old.example"), flow.prospect("b@plain.example")
    record(flow, old, "2027-01-10 10:00")
    record(flow, plain, START, timing="later")
    flow.run("configure_operations", encode(DATED), START)
    far, near = flow.prospect("c@far.example"), flow.prospect("d@near.example")
    record(flow, far, START, **later(115))
    record(flow, near, START, **later(95))
    expected = [
        (near, "occasion_near"),
        (far, "occasion_near"),
        (plain, "occasion_undated"),
        (old, None),
    ]
    assert researching(flow, 25)[0] == expected
