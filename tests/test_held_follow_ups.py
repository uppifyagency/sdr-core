"""A follow-up held after a failure or an automatic reply always has a reason and a lane."""

from dataclasses import replace

import pytest
from samples import research
from test_qualification import AUTO, LATER, begun, fail_second, queue, stuck, study
from test_sequence import BUYER, CHOICES, Flow, local
from test_sequence_integration import DUE, START, ingest

from sdr_core.core.activity import StepDeferred
from sdr_core.core.codec import encode
from sdr_core.core.model import CommandRejected
from sdr_core.core.queue import build_queue
from sdr_core.core.report import report, report_text

OTHER = "desk@acme.example"


def first_failed_then_sent(to_failed=BUYER):
    """Step 1 fails once, then a new draft of step 1 is accepted for the buyer."""
    flow = Flow()
    payload = {"name": "Acme", "contacts": [{"email": BUYER}, {"email": OTHER}]}
    payload |= {"country": "IT", "segment": "restaurants"}
    flow.buyer = flow.run("add_prospect", payload, "2027-01-04 08:00")["prospectId"]
    flow.prepare("tried", flow.buyer, to_failed, 1, START)
    flow.sync(START)
    flow.reserve("tried", START)
    flow.outcome("tried", "failed", START)
    flow.send("first", flow.buyer, BUYER, 1, "2027-02-01 10:30")
    flow.sync(DUE)
    return flow


def test_a_failed_step_sent_again_to_the_same_address_holds_nothing():
    flow = first_failed_then_sent()
    data = queue(flow)
    assert [row["prospectId"] for row in data["followUps"]] == [flow.buyer]
    assert data["deferred"]["followUp"]["counts"] == {}


def test_a_failure_to_another_address_still_holds():
    flow = first_failed_then_sent(OTHER)
    assert queue(flow)["followUps"] == []
    assert stuck(flow, DUE) == [(flow.buyer, "failed_attempt")]


def test_a_failure_reserved_after_the_accepted_send_still_holds():
    flow = first_failed_then_sent()
    tried = flow.crm.outbox["tried"]
    late = local("2027-02-01 11:00")
    attempt = replace(tried.attempts[-1], reserved_at=late, outcome_at=late)
    outbox = {**flow.crm.outbox, "tried": replace(tried, attempts=(attempt,))}
    crm = replace(flow.crm, outbox=outbox)
    rows = build_queue(crm, crm.operations, local(DUE)).as_json()["toResearch"]
    assert [(row["prospectId"], row["hold"]) for row in rows] == [(flow.buyer, "failed_attempt")]


def test_a_failed_follow_up_without_an_accepted_retry_still_holds():
    flow = begun()
    fail_second(flow)
    with pytest.raises(StepDeferred, match="failed_attempt"):
        flow.prepare("retry", flow.buyer, BUYER, 2, DUE)
    assert stuck(flow, DUE) == [(flow.buyer, "failed_attempt")]


def test_an_inherited_subject_with_lost_accents_is_refused():
    flow = begun()
    first = flow.crm.outbox["first"]
    damaged = replace(first, subject="A quieter caf? terrace")
    flow.crm = replace(flow.crm, outbox={**flow.crm.outbox, "first": damaged})
    with pytest.raises(CommandRejected, match="accents are lost"):
        flow.prepare("second", flow.buyer, BUYER, 2, DUE)


def test_notes_with_lost_accents_still_reach_the_first_contact():
    """Notes keep only their shape and word limits on reading: no accent rule applies to them."""
    flow = Flow()
    flow.buyer = flow.prospect(BUYER)
    notes = encode(research())["notes"]
    notes["details"] = ["a na?ve mural", *notes["details"][1:]]
    payload = dict(prospectId=flow.buyer, research=encode(research()) | {"notes": notes})
    flow.run("record_dossier", payload | {"choices": CHOICES}, START)
    flow.sync(START)
    (row,) = queue(flow, START)["newContacts"]
    assert row["notes"]["details"][0] == "a na?ve mural"


def crowded():
    """A held follow-up while enough studied accounts wait to fill today's sends."""
    flow = begun()
    fail_second(flow)
    for n in range(40):
        pid = flow.prospect(f"b{n}@company{n}.example")
        study(flow, pid, DUE)
    return flow


def test_a_held_follow_up_keeps_its_lane_when_new_research_is_not_needed():
    data = queue(crowded())
    assert data["toClassify"] == [] and [r for r in data["toResearch"] if "hold" not in r] == []
    assert [(r["prospectId"], r["hold"]) for r in data["toResearch"]] == [
        (data["toResearch"][0]["prospectId"], "failed_attempt")
    ]


def test_outside_the_send_window_a_held_follow_up_is_counted_but_not_offered():
    flow = crowded()
    data = queue(flow, "2027-02-06 10:00")  # Saturday
    assert data["toResearch"] == []
    assert data["deferred"]["followUp"]["counts"] == {"failed_attempt": 1}


def test_the_daily_report_names_the_held_follow_ups():
    flow = begun()
    data = report(flow.crm, flow.crm.operations.profile, local("2027-02-05 18:30"))
    assert "Follow-ups held" not in report_text(data, fresh=True)
    fail_second(flow)
    ingest(flow, "away", body="Out of office.", headers=AUTO)
    data = report(flow.crm, flow.crm.operations.profile, local("2027-02-05 18:30"))
    assert data["heldFollowUps"] == {"failed_attempt": 1}
    assert "Follow-ups held until a new dossier: failed_attempt: 1" in report_text(data, fresh=True)
    study(flow, flow.buyer, LATER)
    data = report(flow.crm, flow.crm.operations.profile, local(LATER))
    assert "heldFollowUps" not in data
