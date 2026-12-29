"""Follow-ups that keep moving, the targeted search and the named reasons of every stop."""

import json
from collections import Counter

import pytest
from samples import research
from test_qualification import (
    DISTANT,
    GATED,
    STRICT,
    begun,
    configured,
    fail_second,
    queue,
    study,
)
from test_sequence import BUYER, CHOICES, RULES, local
from test_sequence_integration import DUE, START, ingest

from sdr_core.core.codec import encode
from sdr_core.core.commands import rebuild
from sdr_core.core.research import parse_dossier_policy
from sdr_core.lanes.queue import Lane, choose_lane, lane_queue, summarize

GENERIC = dict(access="generic")
NEXT = "2027-02-02 10:00"


@pytest.mark.parametrize("changes", [GENERIC, {"timing": "later"}, {"timing": "unknown"}])
def test_a_started_sequence_does_not_wait_for_a_decision_maker_or_a_date(changes):
    flow = begun()
    study(flow, flow.buyer, DUE, **changes)
    data = queue(flow)
    assert [row["prospectId"] for row in data["followUps"]] == [flow.buyer]
    assert data["deferred"]["followUp"]["counts"] == {}
    flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    assert flow.reserve("second", DUE)["status"] == "sending"


def test_an_exclusion_still_stops_a_started_sequence():
    flow = begun()
    study(flow, flow.buyer, DUE, access="unreachable")
    data = queue(flow)
    assert data["followUps"] == []
    assert data["deferred"]["followUp"]["counts"] == {"review": 1}


def test_a_dossier_that_lacks_only_the_decision_maker_comes_before_new_companies():
    flow = configured(STRICT)
    new = flow.prospect("new@fresh.example")
    weak = flow.prospect("weak@weak.example")
    good = flow.prospect("good@good.example")
    study(flow, weak, START, **GENERIC)
    study(flow, good, START, budget="documented", **GENERIC)
    data = queue(flow, START)
    assert [row["prospectId"] for row in data["toResearch"]] == [good, weak, new]
    assert [row.get("missing") for row in data["toResearch"]] == [["access"], ["access"], None]
    assert data["deferred"]["firstContact"]["counts"] == {}
    assert data["newContacts"] == []


def test_the_targeted_search_alone_gives_the_research_lane_work():
    flow = configured(STRICT)
    study(flow, flow.prospect(BUYER), START, **GENERIC)
    assert choose_lane(summarize(queue(flow, START))) is Lane.RESEARCH


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        (dict(GENERIC, timing="later"), "monitor"),
        (dict(GENERIC, rooms="unclear"), "research"),
        (dict(GENERIC, need="covered"), "excluded"),
        (dict(access="to_verify"), "excluded"),
        (dict(GENERIC, rooms="unclear", need="partial", timing="now"), "research"),
    ],
)
def test_other_gaps_do_not_ask_for_the_targeted_search(changes, reason):
    flow = configured(STRICT)
    study(flow, flow.prospect(BUYER), START, **changes)
    data = queue(flow, START)
    assert data["toResearch"] == []
    assert data["deferred"]["firstContact"]["counts"] == {reason: 1}


def test_a_search_that_finds_the_decision_maker_opens_the_first_contact():
    flow = configured(STRICT)
    pid = flow.prospect(BUYER)
    study(flow, pid, START, **GENERIC)
    assert pid not in flow.crm.parked
    study(flow, pid, "2027-02-01 10:05")
    assert pid not in flow.crm.parked
    flow.sync("2027-02-01 10:05")
    assert [r["prospectId"] for r in queue(flow, "2027-02-01 10:05")["newContacts"]] == [pid]


def test_a_search_that_finds_nothing_pauses_the_company_for_thirty_days():
    flow = configured(STRICT)
    pid = flow.prospect(BUYER)
    study(flow, pid, START, **GENERIC)
    study(flow, pid, "2027-02-01 10:05", **GENERIC)
    parked = flow.crm.parked[pid]
    assert parked.until.isoformat() == "2027-03-03"
    assert parked.reason == "searched again, still missing: access"
    data = queue(flow, NEXT)
    assert data["toResearch"] == []
    assert data["stopped"]["firstContact"] == {"parked": 1}
    (row,) = queue(flow, "2027-03-03 10:05")["toResearch"]  # expired by then: a full study
    assert row["prospectId"] == pid and "missing" not in row
    assert flow.crm == rebuild(flow.ledger.values())


def test_the_search_never_changes_an_existing_pause_or_a_started_sequence():
    flow = configured(STRICT)
    pid = flow.prospect(BUYER)
    study(flow, pid, START, **GENERIC)
    flow.run("park", dict(prospectId=pid, reason="Closed", until="2027-06-01"), START)
    study(flow, pid, "2027-02-01 10:05", **GENERIC)
    assert flow.crm.parked[pid].reason == "Closed"
    started = begun(STRICT)
    study(started, started.buyer, DUE, **GENERIC)
    study(started, started.buyer, "2027-02-05 10:05", **GENERIC)
    assert not started.crm.parked


def test_a_profile_without_the_targeted_search_keeps_its_earlier_decisions():
    flow = configured(GATED)
    pid = flow.prospect(BUYER)
    study(flow, pid, START, **GENERIC)
    study(flow, pid, "2027-02-01 10:05", **GENERIC)
    assert not flow.crm.parked
    data = queue(flow, "2027-02-01 10:05")
    assert data["toResearch"] == []
    assert data["deferred"]["firstContact"]["counts"] == {"research": 1}
    table = json.loads(RULES.document)["dossier"]
    del table["first_contact"]["search_first"]
    assert parse_dossier_policy(table).first_contact.search_first == ()


def test_every_company_before_a_first_contact_is_work_deferred_or_stopped_for_a_named_reason():
    flow = configured()
    flow.sync(START)
    ids = {
        name: flow.prospect(f"b@{name}.example")
        for name in ("ready", "fresh", "search", "wait", "parked", "refused", "suppressed")
    }
    for name in ids.keys() - {"fresh"}:
        study(flow, ids[name], START)
    study(flow, ids["search"], START, **GENERIC)
    study(flow, ids["wait"], START, timing="later")
    flow.run("park", dict(prospectId=ids["parked"], reason="Closed"), START)
    flow.run(
        "suppress_recipient",
        dict(address="b@suppressed.example", reason="opt_out", evidence="Phone call."),
        START,
    )
    ingest(
        flow,
        "no",
        "b@refused.example",
        "Grazie, non siamo interessati.",
        at=local(START).isoformat(),
    )
    unsorted = dict(name="Unsorted", contacts=[{"email": "b@unsorted.example"}], country="IT")
    ids["unsorted"] = flow.run("add_prospect", unsorted, START)["prospectId"]
    data = queue(flow, START)
    work = [row["prospectId"] for key in ("newContacts", "toResearch") for row in data[key]]
    assert sorted(work) == sorted(ids[name] for name in ("ready", "fresh", "search"))
    assert data["deferred"]["firstContact"]["counts"] == {"monitor": 1}
    stopped = data["stopped"]["firstContact"]
    assert stopped == {
        "no_segment": 1,
        "parked": 1,
        "stopped_by_mail": 1,
        "suppressed": 1,
    }
    assert len(work) + 1 + sum(stopped.values()) == len(ids)


def test_every_started_sequence_is_work_deferred_or_stopped_for_a_named_reason():
    flow = configured()
    names = ("due", "held", "replied", "parked", "flying", "removed", "deal", "late")
    ids = {}
    for n, name in enumerate(names):
        to = f"b@{name}.example"
        ids[name] = flow.prospect(to)
        when = "2027-02-02 10:00" if name == "late" else f"2027-02-01 1{n // 3}:{n % 3 * 20:02}"
        flow.send(name, ids[name], to, 1, when)
    flow.sync(DUE)
    study(flow, ids["held"], DUE, need="covered")
    ingest(
        flow,
        "answer",
        "b@replied.example",
        "Can we talk?",
        at=local("2027-02-03 10:00").isoformat(),
    )
    flow.run("park", dict(prospectId=ids["parked"], reason="Closed"), DUE)
    flow.prepare("flying2", ids["flying"], "b@flying.example", 2, DUE)
    flow.reserve("flying2", DUE)
    contacts = [{"email": "other@removed.example"}]
    flow.run("edit_prospect", dict(prospectId=ids["removed"], name="X", contacts=contacts), DUE)
    ingest(
        flow,
        "colleague",
        "c@deal.example",
        "Can we talk?",
        threadId="T-deal",
        at=local(DUE).isoformat(),
    )
    flow.sync(DUE)
    data = queue(flow)
    assert [row["prospectId"] for row in data["followUps"]] == [ids["due"]]
    assert data["deferred"]["followUp"]["counts"] == {"review": 1}
    stopped = data["stopped"]["followUp"]
    assert sum(stopped.values()) + 2 == len(names)
    expected = {"contact_removed": 1, "in_flight": 1, "not_due": 1, "parked": 1, "replied": 2}
    assert stopped == expected


def test_a_pause_and_a_hold_are_named():
    flow = begun()
    assert queue(flow)["stopped"]["followUp"] == {}
    fail_second(flow)
    data = queue(flow)
    assert data["stopped"]["followUp"] == {}
    assert data["deferred"]["followUp"]["counts"] == {"failed_attempt": 1}
    flow.run("pause_follow_ups", {"reason": "Holiday"}, DUE)
    assert queue(flow)["stopped"]["followUp"] == {"paused": 1}


def test_stop_counts_carry_no_ids_and_create_no_lane_work():
    flow = configured()
    pid = flow.prospect(BUYER)
    flow.run("park", dict(prospectId=pid, reason="Closed", until="2027-03-01"), START)
    data = queue(flow, "2027-02-06 10:00")
    assert data["stopped"] == {"firstContact": {"parked": 1}, "followUp": {}}
    assert pid not in json.dumps(data["stopped"]) and not data["hasWork"]
    assert all("stopped" not in lane_queue(data, lane) for lane in Lane)


def test_the_queue_offers_exactly_the_steps_that_prepare_accepts():
    """No hidden stop: a listed step is accepted and one left out for a rule is refused."""
    levels = [{}, GENERIC, {"timing": "later"}, {"need": "covered"}, {"rooms": "unclear"}]
    offered = Counter()
    for step, when in ((1, START), (2, DUE)):
        for changes in levels:
            flow = begun() if step == 2 else configured()
            pid = flow.buyer if step == 2 else flow.prospect(BUYER)
            flow.sync(when)
            facts = research(sources=("https://acme.example/contact",))
            payload = dict(prospectId=pid, research=encode(facts), choices=CHOICES | changes)
            if changes.get("timing") == "later":
                payload["occasionDate"] = DISTANT
            flow.run("record_dossier", payload, when)
            data = queue(flow, when)
            listed = bool(data["followUps" if step == 2 else "newContacts"])
            try:
                flow.prepare("next", pid, BUYER, step, when)
                accepted = True
            except ValueError:
                accepted = False
            assert listed is accepted, (step, changes)
            offered[step] += listed
    assert offered == {1: 2, 2: 4}
