"""Internal findings can request more work, never a send."""

import hashlib
import json
from dataclasses import replace

import pytest
from samples import research
from test_qualification import queue, rules, study
from test_sequence import BUYER, CHOICES, Flow, local
from test_sequence_integration import START, ingest

from sdr_core.core.codec import encode
from sdr_core.core.commands import rebuild
from sdr_core.core.model import CommandRejected
from sdr_core.core.queue import build_queue
from sdr_core.lanes.queue import Lane, choose_lane, summarize

NOW = "2027-02-01 10:05"
NEXT = "2027-02-01 10:10"
CHECKS = {"authority": {"access": ["decision_maker"]}, "occasion": {"timing": ["now"]}}


def enable(flow, limit=60):
    profile = rules(
        lambda data: data.update(decision_evidence=dict(checks=CHECKS, reviews_per_day=limit))
    )
    flow.run("configure_operations", encode(profile), START)


def legacy(count=1, limit=60):
    flow = Flow()
    for i in range(count):
        pid = flow.prospect(BUYER if not i else f"lead{i}@other.example", START)
        study(flow, pid, START, rooms="none")
    enable(flow, limit)
    flow.sync(NOW)
    return flow, next(iter(flow.crm.prospects))


def facts():
    return dict(
        authority=dict(
            query="Acme approval process",
            finding="Acme publishes the director's mandate.",
            source=research().sources[0],
            confirmed=True,
        ),
        occasion=dict(
            query="Acme opening date",
            finding="The opening is scheduled for May.",
            source=research().sources[1],
            confirmed=True,
        ),
    )


def review(pid, **changes):
    return (
        dict(
            prospectId=pid,
            name="Acme",
            dossierAt=local(START).isoformat(),
            previousVersion=0,
            outcome="opportunity",
            facts=facts(),
            nextAction="Read the new public notice.",
        )
        | changes
    )


def dossier(pid, **changes):
    return (
        dict(prospectId=pid, research=encode(research()), choices=CHOICES, evidence=facts())
        | changes
    )


@pytest.mark.parametrize("intermediate", [False, True], ids=["canonical", "two-null-keys"])
def test_pre_evidence_draft_keeps_its_context_and_reserves_on_replay(intermediate):
    flow = Flow()
    pid = flow.prospect(BUYER)
    flow.sync(START)
    first = flow.prepare("old", pid, BUYER, 1, START)
    prospect = flow.crm.prospects[pid]
    record = encode(prospect)
    assert "dossierReviews" not in record
    assert set(record["dossier"]) == {"research", "choices", "at"}
    assert record["city"] is record["sourceKey"] is None
    with_nulls = hashlib.sha256(json.dumps([record, None], sort_keys=True).encode()).hexdigest()
    del record["city"], record["sourceKey"]
    canonical = hashlib.sha256(json.dumps([record, None], sort_keys=True).encode()).hexdigest()
    assert canonical != with_nulls
    item = flow.crm.outbox["old"]
    assert item.context_digest == canonical
    approved = with_nulls if intermediate else canonical
    # Simulate the format of an already approved snapshot, independently of ledger replay.
    flow.crm = replace(flow.crm, outbox={"old": replace(item, context_digest=approved)})
    ready = flow.crm
    view = build_queue(ready, ready.operations, local(START)).as_json()
    assert view["newContacts"][0]["preparedId"] == "old"
    assert view == queue_from_ledger(flow)
    changed = replace(prospect, dossier=replace(prospect.dossier, at=local(NOW)))
    flow.crm = replace(ready, prospects={pid: changed})
    with pytest.raises(CommandRejected, match="changed since preparation"):
        flow.reserve("old", NOW)
    flow.crm = ready
    assert flow.prepare("old", pid, BUYER, 1, START) == first
    assert flow.reserve("old", START)["status"] == "sending"
    enable(flow)
    assert flow.crm.outbox["old"].context_digest == approved
    # Only the approval format is absent from the log. Compare every other field exactly.
    replayed = rebuild(flow.ledger.values())
    assert replayed.outbox["old"].context_digest == canonical
    assert replayed == replace(
        flow.crm, outbox={"old": replace(flow.crm.outbox["old"], context_digest=canonical)}
    )


def queue_from_ledger(flow):
    replayed = rebuild(flow.ledger.values())
    return build_queue(replayed, replayed.operations, local(START)).as_json()


@pytest.mark.parametrize("outcome", ["opportunity", "exclude", "revisit"])
def test_review_never_promotes_and_expires_from_review_time(outcome):
    flow, pid = legacy()
    (row,) = queue(flow, NOW)["toReview"]
    assert row["previousVersion"] == 0 and not {"email", "dossier"} & row.keys()
    payload = review(pid, outcome=outcome)
    result = flow.run("review_dossier", payload, NOW, "review")
    assert result == flow.run("review_dossier", payload, NEXT, "review")
    view = queue(flow, NOW)
    assert not view["newContacts"] and not view["toReview"]
    assert bool(view["toResearch"]) == (outcome == "opportunity")
    if outcome != "opportunity":
        assert view["deferred"]["firstContact"]["counts"] == {outcome: 1}
        assert not queue(flow, "2027-03-03 10:04")["toResearch"]
    assert queue(flow, "2027-03-03 10:05")["toResearch"][0]["fullReview"]
    with pytest.raises(CommandRejected):
        flow.prepare("draft", pid, BUYER, 1, NOW)


def test_date_parking_allows_only_internal_reviews_and_versions_survive_replacement():
    flow, pid = legacy()
    flow.run("park", dict(prospectId=pid, reason="wait", until="2027-02-02"), START)
    before = flow.crm.prospects[pid].dossier
    assert queue(flow, NOW)["toReview"][0]["parked"]
    flow.run("review_dossier", review(pid), NOW)
    with pytest.raises(CommandRejected, match="stale"):
        flow.run("review_dossier", review(pid), NEXT)
    flow.run("review_dossier", review(pid, previousVersion=1), NEXT)
    assert flow.crm.prospects[pid].dossier == before
    assert not queue(flow, NEXT)["toResearch"]
    with pytest.raises(CommandRejected, match="parked"):
        flow.run("record_dossier", dossier(pid), "2027-02-01 11:00")
    later = "2027-02-02 10:00"
    assert queue(flow, later)["toResearch"]
    flow.run("record_dossier", dossier(pid, choices=CHOICES | {"rooms": "none"}), later)
    with pytest.raises(CommandRejected, match="stale"):
        flow.run("review_dossier", review(pid, previousVersion=2), later)
    assert not queue(flow, later)["toReview"]
    assert len(flow.crm.prospects[pid].dossier_reviews) == 2


@pytest.mark.parametrize("stop", ["suppress", "reply", "requalify", "sent"])
def test_stops_apply_to_queue_and_direct_command(stop):
    flow, pid = legacy()
    if stop == "suppress":
        flow.run("suppress_recipient", dict(address=BUYER, reason="opt_out", evidence="stop"), NOW)
    elif stop == "reply":
        ingest(flow, "response", when=NOW)
    elif stop == "sent":
        ingest(
            flow, "sent", sender="agent@sender.example", direction="outbound", to=[BUYER], when=NOW
        )
    else:
        flow.run("park", dict(prospectId=pid, reason="archive", requalify=True), NOW)
    assert not queue(flow, NOW)["reviewCount"]
    with pytest.raises(CommandRejected):
        flow.run("review_dossier", review(pid), NOW)


def test_limits_count_all_rows_and_never_consume_new_dossier_budget():
    flow, pid = legacy(61, 6)
    view = queue(flow, NOW)
    assert view["reviewCount"] == 61 and len(view["toReview"]) == 5
    assert not view["toResearch"] and not view["needProspects"]
    assert choose_lane(summarize(view)) == Lane.RESEARCH
    assert not queue(flow, "2027-02-01 22:00")["toReview"]
    for i in range(6):
        flow.run("review_dossier", review(pid, previousVersion=i), NOW)
    view = queue(flow, NOW)
    assert view["reviewCount"] == 60 and not view["toReview"] and not view["hasWork"]
    with pytest.raises(CommandRejected, match="limit"):
        flow.run("review_dossier", review(pid, previousVersion=6), NOW)
    assert len(queue(flow, "2027-02-02 10:00")["toReview"]) == 5


def test_identity_and_templates_across_history():
    flow, pid = legacy(2)
    other = list(flow.crm.prospects)[1]
    for changes in (
        dict(name="Wrong"),
        dict(dossierAt=local(NOW).isoformat()),
        dict(outcome="send"),
        dict(previousVersion=True),
    ):
        with pytest.raises(ValueError):
            flow.run("review_dossier", review(pid, **changes), NOW)
    flow.run("review_dossier", review(pid), NOW)
    second = review(pid, previousVersion=1)
    second["facts"]["authority"]["finding"] = "A different officer now holds authority."
    flow.run("review_dossier", second, NEXT)
    with pytest.raises(CommandRejected, match="reused"):
        flow.run("review_dossier", review(other, nextAction="A different action"), NEXT)
    with pytest.raises(CommandRejected, match="reused"):
        flow.run("record_dossier", dossier(other), NEXT)


def test_only_new_proven_dossier_can_open_a_step_and_identity_is_rechecked():
    flow, pid = legacy()
    flow.run("review_dossier", review(pid), NOW)
    with pytest.raises(CommandRejected):
        flow.run("record_dossier", dossier(pid), NOW)
    for change in (
        dict(query="FakeAcme director"),
        dict(source="https://news.example/search"),
        dict(source="https://other.example/x"),
        dict(confirmed=False),
        dict(confirmed=1),
        dict(finding=facts()["occasion"]["finding"]),
    ):
        payload = dossier(pid)
        payload["evidence"]["authority"].update(change)
        with pytest.raises(ValueError):
            flow.run("record_dossier", payload, NEXT)
    flow.run("record_dossier", dossier(pid), NEXT)
    flow.sync(NEXT)
    assert queue(flow, NEXT)["newContacts"]
    flow.prepare("proof", pid, BUYER, 1, NEXT)
    flow.run(
        "edit_prospect",
        dict(
            prospectId=pid,
            name="Different",
            contacts=[dict(email=BUYER)],
            country="IT",
            segment="restaurants",
        ),
        NEXT,
    )
    assert not queue(flow, NEXT)["newContacts"]
    with pytest.raises(CommandRejected):
        flow.reserve("proof", NEXT)


@pytest.mark.parametrize(
    "table",
    [
        dict(checks={}),
        dict(checks=CHECKS, reviews_per_day=True),
        dict(checks=CHECKS | {"other": {"unknown": ["x"]}}),
    ],
)
def test_invalid_profile(table):
    with pytest.raises(ValueError):
        rules(lambda data: data.update(decision_evidence=table))


def test_review_to_research_is_progress_even_for_the_same_prospect():
    from sdr_core.lanes.queue import fingerprint

    flow, pid = legacy()
    before = summarize(queue(flow, NOW))
    flow.run("review_dossier", review(pid), NOW)
    after = summarize(queue(flow, NOW))
    assert before.to_review == after.to_research == (pid,)
    assert fingerprint(before, Lane.RESEARCH) != fingerprint(after, Lane.RESEARCH)


def test_adopting_evidence_requires_a_new_dossier_even_for_an_old_high_score():
    flow = Flow()
    pid = flow.prospect(BUYER)
    study(flow, pid, START)
    enable(flow)
    flow.sync(NOW)
    view = queue(flow, NOW)
    assert not view["newContacts"] and view["toResearch"][0]["fullReview"]
    with pytest.raises(CommandRejected, match="decision evidence"):
        flow.prepare("unproved", pid, BUYER, 1, NOW)
    with pytest.raises(CommandRejected):
        flow.run("review_dossier", review(pid), NOW)
    with pytest.raises(CommandRejected):
        study(flow, pid, NOW)
    flow.run("record_dossier", dossier(pid), NOW)
    assert queue(flow, NOW)["newContacts"]
