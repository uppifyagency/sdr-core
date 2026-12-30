"""First-contact gate, follow-up continuity, requalification parking and visible deferrals."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from samples import AT, research
from test_research import BEST, BISTRO, POLICY, REGISTRY
from test_sequence import BUYER, CHOICES, RULES, Flow, local
from test_sequence_integration import DUE, START, ingest
from test_statechart import QUESTION, THREAD, accept, answer

from sdr_core.core import work
from sdr_core.core.activity import StepDeferred
from sdr_core.core.codec import decode, encode
from sdr_core.core.commands import rebuild
from sdr_core.core.model import CommandRejected, CrmState, Dossier, Parked, SegmentId
from sdr_core.core.operations_profile import OperationsProfile, _digest
from sdr_core.core.queue import SAMPLE, build_queue
from sdr_core.core.research import (
    FirstContact,
    FollowUp,
    Hold,
    Tier,
    archive,
    first_contact,
    follow_up,
    parse_dossier_policy,
    score,
)
from sdr_core.core.store import Snapshot, Store
from sdr_core.lanes.queue import Lane, choose_lane, fingerprint, load_queue, summarize
from sdr_core.profile import ProfileError

AUTO = {"Auto-Submitted": "auto-replied"}
LATER = "2027-02-05 10:05"


def lead(**changes):
    return replace(BISTRO, dossier=Dossier(research(), BEST | changes, AT))


def outcome(prospect, policy=POLICY):
    return first_contact(policy, REGISTRY, prospect, AT).outcome


def rules(change) -> OperationsProfile:
    data = json.loads(RULES.document)
    change(data["dossier"])
    document = json.dumps(data)
    return OperationsProfile(RULES.version, document, _digest(RULES.version, document))


def _strict(dossier):
    dossier.pop("track_access")
    dossier["first_contact"]["require"]["access"] = ["decision_maker"]
    dossier["axes"]["access"]["points"]["generic"] = 1
    dossier["first_contact"]["search_first"] = ["access"]


STRICT = rules(_strict)


def _gated(dossier):
    """A profile may still stop follow-ups on its own levels, and skip the targeted search."""
    _strict(dossier)
    del dossier["first_contact"]["search_first"]
    dossier["follow_up"].update(
        require={"access": ["decision_maker"]}, monitor={"timing": ["unknown", "later"]}
    )


GATED = rules(_gated)


def configured(profile=None):
    flow = Flow()
    if profile:
        flow.run("configure_operations", encode(profile), "2027-01-04 08:00")
    return flow


def begun(profile=None):
    flow = configured(profile)
    flow.buyer = flow.prospect(BUYER)
    flow.send("first", flow.buyer, BUYER, 1, START)
    flow.sync(DUE)
    return flow


# An occasion far enough ahead to stay upcoming in every test that waits on `later`.
DISTANT = "2028-06-01"


def study(flow, pid, when, **changes):
    payload = dict(prospectId=pid, research=encode(research()), choices=CHOICES | changes)
    if changes.get("timing") == "later":
        payload["occasionDate"] = DISTANT
    flow.run("record_dossier", payload, when)


def queue(flow, when=DUE):
    assert rebuild(flow.ledger.values()) == flow.crm == decode(CrmState, encode(flow.crm))
    return build_queue(flow.crm, flow.crm.operations, local(when)).as_json()


def test_best_dossier_opens_the_review_and_the_follow_ups():
    assert first_contact(POLICY, REGISTRY, BISTRO, AT).reason is None
    assert outcome(BISTRO) == FirstContact.REVIEW
    assert follow_up(POLICY, BISTRO) == FollowUp.CONTINUE


@pytest.mark.parametrize("changes", [{"access": "generic"}, {"rooms": "unclear"}])
def test_a_score_above_the_threshold_does_not_replace_a_required_level(changes):
    prospect = lead(**changes)
    rating = score(POLICY, REGISTRY, prospect, prospect.dossier)
    assert rating.score >= POLICY.a_from and rating.tier == Tier.A
    decision = first_contact(STRICT.dossier, REGISTRY, prospect, AT)
    assert decision.outcome == FirstContact.RESEARCH
    (axis,) = changes
    assert decision.reason == f"required level missing: {axis} is {changes[axis]}"


@pytest.mark.parametrize("timing", ["later", "unknown"])
def test_wait_comes_before_missing_levels_and_after_exclusions(timing):
    waiting = lead(timing=timing, access="generic", rooms="unclear", budget="unknown")
    assert outcome(waiting) == FirstContact.MONITOR
    assert follow_up(GATED.dossier, waiting) == FollowUp.TIMING
    excluded = lead(timing=timing, need="covered")
    assert outcome(excluded) == FirstContact.EXCLUDED
    assert follow_up(GATED.dossier, excluded) == FollowUp.REVIEW


def test_an_unknown_budget_alone_does_not_keep_a_first_contact_out():
    assert outcome(lead(budget="unknown")) == FirstContact.REVIEW
    # Every other gate still applies.
    assert outcome(lead(budget="unknown", need="covered")) == FirstContact.EXCLUDED
    assert outcome(lead(budget="unknown", rooms="unclear")) == FirstContact.RESEARCH
    assert outcome(lead(budget="unknown", timing="unknown")) == FirstContact.MONITOR


SALES = "https://bistro.example/book-the-new-room"


def later(page=SALES, sources=(SALES,), timing="later"):
    found = research(sources=(*research().sources, *sources))
    dossier = Dossier(found, BEST | {"timing": timing}, AT, level_sources={"timing": page})
    return replace(BISTRO, dossier=dossier)


def test_a_later_opening_waits_unless_a_source_shows_it_already_sells():
    decision = first_contact(POLICY, REGISTRY, lead(timing="later"), AT)
    assert decision.outcome == FirstContact.MONITOR
    assert decision.reason == "monitor: timing is later without a source that shows it"
    assert outcome(later()) == FirstContact.REVIEW
    # The page must be among the sources, and it opens only the level it was given for.
    assert outcome(later(sources=())) == FirstContact.MONITOR
    assert outcome(later(timing="unknown")) == FirstContact.MONITOR
    assert (
        outcome(
            replace(
                later(),
                dossier=replace(
                    later().dossier, choices=BEST | {"timing": "later", "need": "covered"}
                ),
            )
        )
        == FirstContact.EXCLUDED
    )
    # A policy without the rule ignores the page.
    data = json.loads(RULES.document)["dossier"]
    data["first_contact"].pop("with_source")
    data["first_contact"]["monitor"]["timing"] = ["unknown", "later"]
    assert outcome(later(), parse_dossier_policy(data)) == FirstContact.MONITOR


def test_record_dossier_accepts_a_level_source_only_for_its_level_and_among_sources():
    flow = Flow()
    pid = flow.prospect(BUYER)
    found = encode(research(sources=(*research().sources, SALES)))
    base = dict(prospectId=pid, research=found, choices=CHOICES | {"timing": "later"})
    base["occasionDate"] = DISTANT
    for timing, sources, error in (
        ("now", {"timing": SALES}, "only for a level"),
        ("later", {"rooms": SALES}, "only for a level"),
        ("later", {"timing": "https://other.example/tickets"}, "one of the sources"),
    ):
        payload = base | dict(choices=CHOICES | {"timing": timing}, levelSources=sources)
        payload["occasionDate"] = DISTANT
        with pytest.raises(CommandRejected, match=error):
            flow.run("record_dossier", payload, DUE)
    flow.run("record_dossier", base | dict(levelSources={"timing": SALES}), DUE)
    dossier = flow.crm.prospects[pid].dossier
    assert dossier.level_sources == {"timing": SALES}
    rules = flow.crm.operations
    decision = first_contact(rules.dossier, rules.registry, flow.crm.prospects[pid], local(DUE))
    assert decision.outcome == FirstContact.REVIEW
    assert "monitor" not in queue(flow)["deferred"]["firstContact"]["counts"]
    # A dossier without the field encodes exactly as before.
    assert "levelSources" not in encode(Dossier(research(), CHOICES, AT))


def test_a_check_nobody_made_is_not_a_check_that_found_nothing(tmp_path):
    extra = dict(description="Is the building listed?", points={"no": 0, "yes": 0})
    extra["exclude"] = {"yes": "the building is listed"}
    data = json.loads(RULES.document)["dossier"]
    data["axes"]["listed"] = extra
    policy = parse_dossier_policy(data)
    rating = score(policy, REGISTRY, BISTRO, BISTRO.dossier)
    assert rating.exclusions == () and rating.unchecked == ("axis 'listed': no valid choice",)
    (stored,) = (archive(tmp_path, [(BISTRO, rating)]).parent / BISTRO.id).glob("*.json")
    assert json.loads(stored.read_text())["exclusions"] == ["axis 'listed': no valid choice"]
    assert rating.tier == Tier.C
    assert outcome(BISTRO, policy) == FirstContact.RESEARCH
    assert follow_up(policy, BISTRO) == FollowUp.REVIEW
    checked = lead(listed="no")
    assert outcome(checked, policy) == FirstContact.REVIEW
    assert follow_up(policy, checked) == FollowUp.CONTINUE
    assert outcome(lead(listed="yes"), policy) == FirstContact.EXCLUDED


def test_segment_and_missing_research_decide_before_the_dossier():
    assert outcome(replace(BISTRO, segment=None)) == FirstContact.EXCLUDED
    closed = replace(BISTRO, segment=SegmentId("music-schools"))
    assert outcome(closed) == FirstContact.EXCLUDED
    assert outcome(replace(BISTRO, country="US")) == FirstContact.EXCLUDED
    assert outcome(replace(BISTRO, dossier=None)) == FirstContact.RESEARCH
    stale = first_contact(POLICY, REGISTRY, BISTRO, AT + POLICY.max_age)
    assert stale.outcome == FirstContact.RESEARCH


def test_follow_ups_ignore_threshold_age_and_segment():
    strict = replace(POLICY, a_from=10, b_from=9)
    weak = lead(rooms="unclear", need="partial", budget="unknown")
    assert score(strict, REGISTRY, weak, weak.dossier).tier == Tier.C
    assert outcome(weak, strict) == FirstContact.RESEARCH
    assert follow_up(strict, weak) == FollowUp.CONTINUE
    closed = replace(weak, segment=SegmentId("music-schools"), country="US")
    assert follow_up(strict, closed) == FollowUp.CONTINUE
    assert follow_up(GATED.dossier, lead(access="generic")) == FollowUp.CONTACT
    assert follow_up(POLICY, replace(BISTRO, dossier=None)) == FollowUp.REVIEW
    assert follow_up(POLICY, lead(access="central")) == FollowUp.REVIEW


def test_a_profile_without_the_new_sections_keeps_its_earlier_decisions():
    data = json.loads(RULES.document)["dossier"]
    del data["first_contact"], data["follow_up"], data["track_access"]
    plain = parse_dossier_policy(data)
    assert plain.follow_up is None and not plain.first_contact.require
    assert outcome(lead(access="generic", timing="later"), plain) == FirstContact.REVIEW
    assert follow_up(plain, replace(BISTRO, dossier=None)) == FollowUp.CONTINUE
    assert POLICY.follow_up.hold_after == (Hold.FAILED_ATTEMPT,)


def test_rules_that_no_dossier_could_satisfy_are_refused():
    data = json.loads(RULES.document)["dossier"]
    data["first_contact"]["require"] |= {"rooms": ["unclear"], "need": ["partial"]}
    assert parse_dossier_policy(data | {"a_from": 9, "b_from": 8})
    with pytest.raises(ProfileError, match="best total is 8, below b_from"):
        parse_dossier_policy(data | {"a_from": 10, "b_from": 9})


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"access": "generic"}, "contact"),
        ({"timing": "later"}, "timing"),
        ({"need": "covered"}, "review"),
    ],
)
def test_follow_up_is_judged_again_at_prepare_queue_and_reserve(changes, reason):
    flow = begun(GATED)
    flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    study(flow, flow.buyer, DUE, **changes)
    with pytest.raises(StepDeferred, match=rf"deferred \({reason}\)"):
        flow.reserve("second", DUE)
    with pytest.raises(StepDeferred, match=rf"deferred \({reason}\)"):
        flow.prepare("again", flow.buyer, BUYER, 2, DUE)
    assert not flow.crm.outbox["second"].attempts
    data = queue(flow)
    assert data["followUps"] == []
    assert data["deferred"]["followUp"] == {
        "counts": {reason: 1},
        "sample": [{"prospectId": flow.buyer, "reason": reason}],
    }


@pytest.mark.parametrize(
    ("changes", "reason"), [({"timing": "later"}, "monitor"), ({"access": "generic"}, "research")]
)
def test_first_contact_draft_is_judged_again_before_reservation(changes, reason):
    flow = configured(GATED)
    pid = flow.prospect(BUYER)
    flow.prepare("draft", pid, BUYER, 1, START)
    flow.sync(START)
    study(flow, pid, START, **changes)
    with pytest.raises(StepDeferred, match=rf"deferred \({reason}\)"):
        flow.reserve("draft", START)
    with pytest.raises(StepDeferred, match=rf"deferred \({reason}\)"):
        flow.prepare("again", pid, BUYER, 1, START)
    assert not flow.crm.outbox["draft"].attempts
    data = queue(flow, START)
    assert data["newContacts"] == [] and data["toResearch"] == []
    assert data["deferred"]["firstContact"]["counts"] == {reason: 1}


def test_follow_up_does_not_need_the_first_contact_levels():
    flow = begun()
    study(flow, flow.buyer, DUE, rooms="unclear", need="partial", budget="unknown")
    prospect = replace(flow.crm.prospects[flow.buyer])
    assert first_contact(RULES.dossier, RULES.registry, prospect, local(DUE)).reason
    assert queue(flow)["followUps"][0]["prospectId"] == flow.buyer
    flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    assert flow.reserve("second", DUE)["status"] == "sending"


def fail_second(flow):
    flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    flow.reserve("second", DUE)
    flow.outcome("second", "failed", DUE)


def test_failed_attempt_holds_follow_ups_until_a_later_dossier():
    flow = Flow()
    flow.buyer, other = flow.prospect(BUYER), flow.prospect("staff@other.example")
    flow.send("first", flow.buyer, BUYER, 1, START)
    flow.send("other", other, "staff@other.example", 1, "2027-02-01 10:30")
    flow.sync(DUE)
    fail_second(flow)
    with pytest.raises(StepDeferred, match="failed_attempt"):
        flow.prepare("retry", flow.buyer, BUYER, 2, DUE)
    data = queue(flow)
    assert data["deferred"]["followUp"]["counts"] == {"failed_attempt": 1}
    assert [row["prospectId"] for row in data["followUps"]] == [other]
    study(flow, flow.buyer, DUE)  # same instant as the failure: not a later review
    assert [row["prospectId"] for row in queue(flow)["followUps"]] == [other]
    study(flow, flow.buyer, LATER)
    assert {row["prospectId"] for row in queue(flow, LATER)["followUps"]} == {flow.buyer, other}
    flow.prepare("retry", flow.buyer, BUYER, 2, LATER)
    assert flow.reserve("retry", LATER)["status"] == "sending"


def test_profile_without_the_hold_keeps_retrying_after_a_failure():
    flow = begun(rules(lambda dossier: dossier["follow_up"].update(hold_after=[])))
    fail_second(flow)
    flow.prepare("retry", flow.buyer, BUYER, 2, DUE)
    assert flow.reserve("retry", DUE)["status"] == "sending"
    assert queue(flow)["deferred"]["followUp"] == {"counts": {}, "sample": []}


AUTO_RULES = rules(lambda dossier: dossier["follow_up"].update(hold_after=["auto_reply"]))


def answered_automatically(**message):
    flow = Flow()
    flow.run("configure_operations", encode(AUTO_RULES), "2027-01-04 08:00")
    flow.buyer = flow.prospect(BUYER)
    flow.research(flow.buyer, "2027-01-28 10:00")
    ingest(flow, "early", headers=AUTO, when="2027-01-29 10:00", threadId="older")
    flow.send("first", flow.buyer, BUYER, 1, START)
    ingest(flow, "elsewhere", "desk@else.example", headers=AUTO, threadId="other", inReplyTo=None)
    flow.sync(DUE)
    flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    assert queue(flow)["followUps"][0]["preparedId"] == "second"
    assert ingest(flow, "away", headers=AUTO, **message)["category"] == "auto_reply"
    flow.sync(DUE)
    return flow


@pytest.mark.parametrize(
    "message",
    [
        pytest.param(dict(threadId=THREAD), id="same thread"),
        pytest.param(dict(sender="buyer+away@acme.example", inReplyTo=None), id="alias"),
        pytest.param(dict(sender="desk@acme-group.example", threadId=THREAD), id="thread only"),
    ],
)
def test_automatic_reply_hold_is_opt_in_and_needs_a_related_later_message(message):
    """An automatic mail before the first send, or from elsewhere after it, holds nothing."""
    flow = answered_automatically(**message)
    with pytest.raises(StepDeferred, match="auto_reply"):
        flow.reserve("second", DUE)
    data = queue(flow)
    assert data["deferred"]["followUp"]["counts"] == {"auto_reply": 1}
    assert [row["messageId"] for row in data["toResearch"]] == ["away"]
    study(flow, flow.buyer, LATER)
    flow.sync(LATER)
    flow.prepare("third", flow.buyer, BUYER, 2, LATER)
    assert flow.reserve("third", LATER)["status"] == "sending"


@pytest.mark.parametrize("legacy", [False, True])
def test_a_dossier_older_than_the_ingestion_does_not_lift_the_automatic_reply_hold(
    tmp_path, legacy
):
    flow = Flow()
    flow.run("configure_operations", encode(AUTO_RULES), "2027-01-04 08:00")
    flow.buyer = flow.prospect(BUYER)
    flow.send("first", flow.buyer, BUYER, 1, START)
    study(flow, flow.buyer, "2027-02-03 10:00")
    ingest(flow, "away", headers=AUTO, threadId=THREAD, at=local("2027-02-02 10:00").isoformat())
    flow.sync(DUE)
    if legacy:
        # A later observation under a new command ID must not replace the first ingest.
        ingest(flow, "away", headers=AUTO, threadId=THREAD, when="2027-02-02 10:00")
        snapshot = Snapshot(flow.revision, crm=flow.crm, ledger=dict(reversed(flow.ledger.items())))
        document = encode(snapshot) | {"schemaVersion": 1}
        del document["crm"]["messages"]["away"]["receivedAt"]
        store = Store(tmp_path)
        store.path.write_text(json.dumps(document))
        loaded = store.read()
        assert loaded.ledger == flow.ledger
        assert json.loads(store.path.read_text()) == document
        flow.crm = loaded.crm
    assert flow.crm.messages["away"].received_at == local(DUE)
    assert queue(flow)["deferred"]["followUp"]["counts"] == {"auto_reply": 1}
    with pytest.raises(StepDeferred, match="auto_reply"):
        flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    study(flow, flow.buyer, LATER)
    flow.sync(LATER)
    flow.prepare("reviewed", flow.buyer, BUYER, 2, LATER)
    assert queue(flow, LATER)["followUps"][0]["preparedId"] == "reviewed"
    assert flow.reserve("reviewed", LATER)["status"] == "sending"


def test_legacy_recovery_preserves_known_times_and_needs_a_matching_ingest(tmp_path):
    flow = Flow()
    ingest(flow, "known")
    ingest(flow, "missing")
    ingest(flow, "unmatched")
    document = encode(Snapshot(flow.revision, crm=flow.crm, ledger=flow.ledger))
    messages = document["crm"]["messages"]
    messages["known"]["receivedAt"] = local(LATER).isoformat()
    messages["missing"]["receivedAt"] = None
    del messages["unmatched"]["receivedAt"]
    document["ledger"].popitem()  # No evidence for the last message.
    store = Store(tmp_path)
    store.path.write_text(json.dumps(document | {"schemaVersion": 1}))
    loaded = store.read().crm.messages
    assert loaded["known"].received_at == local(LATER)
    assert loaded["missing"].received_at == local(DUE)
    assert loaded["unmatched"].received_at is None


def test_a_held_prospect_can_still_be_answered():
    flow = begun()
    fail_second(flow)
    day = local(DUE).date().isoformat()
    park = dict(prospectId=flow.buyer, reason="Imported history", until=day, requalify=True)
    flow.run("park", park, DUE)
    with pytest.raises(StepDeferred, match="requalify"):
        flow.prepare("retry", flow.buyer, BUYER, 2, DUE)
    ingest(flow, "inquiry", body=QUESTION, threadId=THREAD)
    flow.sync(DUE)
    assert queue(flow)["replies"][0]["state"] == "agent"
    answer(flow, "inquiry")
    accept(flow, "answer")
    assert flow.crm.outbox["answer"].status == "sent"


def parked_lead(when="2027-02-01 10:01"):
    flow = Flow()
    flow.buyer = flow.prospect(BUYER)
    flow.research(flow.buyer, START)
    flow.sync(START)
    park = dict(prospectId=flow.buyer, reason="Imported", until="2027-02-01", requalify=True)
    flow.parked = flow.run("park", park, when)
    return flow


def test_expiry_alone_does_not_reopen_a_requalification_parking():
    flow = parked_lead()
    assert flow.parked == {
        "prospectId": flow.buyer,
        "parkedUntil": "2027-02-01",
        "requalify": True,
    }
    with pytest.raises(StepDeferred, match="requalify"):
        flow.prepare("draft", flow.buyer, BUYER, 1, "2027-02-01 10:02")
    months = "2027-04-05 10:00"
    flow.sync(months)
    for when in ("2027-02-01 10:02", months):
        data = queue(flow, when)
        assert data["newContacts"] == [] and data["toResearch"] == []
        assert data["deferred"]["firstContact"]["counts"] == {"requalify": 1}
    study(flow, flow.buyer, months)
    assert queue(flow, months)["newContacts"][0]["prospectId"] == flow.buyer
    assert flow.prepare("draft", flow.buyer, BUYER, 1, months)["status"] == "ready"


def test_requalification_stays_visible_while_its_date_still_runs():
    flow = begun()
    new = flow.prospect("new@fresh.example")
    flow.research(new, DUE)
    parks = [
        dict(prospectId=pid, reason="Imported", until="2027-03-01", requalify=True)
        for pid in (flow.buyer, new)
    ]
    flow.run("park_batch", dict(parks=parks), LATER)
    data = queue(flow, LATER)
    assert data["followUps"] == [] and data["newContacts"] == [] and data["toResearch"] == []
    assert data["deferred"]["followUp"]["counts"] == {"requalify": 1}
    assert data["deferred"]["firstContact"]["counts"] == {"requalify": 1}
    plain = [park | {"requalify": False, "reason": "On leave"} for park in parks]
    study(flow, flow.buyer, "2027-02-05 10:06")
    study(flow, new, "2027-02-05 10:06")
    flow.run("park_batch", dict(parks=plain), "2027-02-05 10:07")
    data = queue(flow, "2027-02-05 10:07")
    assert data["followUps"] == [] and data["newContacts"] == []
    assert data["deferred"]["followUp"]["counts"] == {}
    assert data["deferred"]["firstContact"]["counts"] == {}


def test_requalification_hides_an_unimported_first_send_from_the_history_review():
    flow = Flow()
    pid = flow.prospect(BUYER)
    sent = dict(direction="outbound", to=[BUYER], threadId=THREAD, when=START, inReplyTo=None)
    ingest(flow, "manual", RULES.profile.mailboxes.send, **sent)
    assert [row["prospectId"] for row in queue(flow)["historicalFollowUps"]] == [pid]
    day = local(DUE).date().isoformat()
    flow.run("park", dict(prospectId=pid, reason="Imported", until=day, requalify=True), DUE)
    assert queue(flow)["historicalFollowUps"] == []


def test_requalification_needs_a_complete_dossier_strictly_after_the_parking():
    flow = parked_lead()
    pid = flow.buyer
    study(flow, pid, "2027-02-01 10:01")
    assert work.requalify_pending(flow.crm, pid)
    plain = dict(prospectId=pid, reason="Renovating", until="2027-02-01")
    assert flow.run("park", plain, "2027-02-01 10:03")["requalify"]
    study(flow, pid, "2027-02-01 10:03")
    assert work.requalify_pending(flow.crm, pid)
    study(flow, pid, "2027-02-01 10:04")
    assert not work.requalify_pending(flow.crm, pid)
    empty = replace(flow.crm.prospects[pid].dossier.research, notes=None)
    dossier = replace(flow.crm.prospects[pid].dossier, research=empty)
    incomplete = replace(
        flow.crm, prospects={pid: replace(flow.crm.prospects[pid], dossier=dossier)}
    )
    assert work.requalify_pending(incomplete, pid)
    assert "requalify" not in flow.run("park", plain, "2027-02-01 10:05")
    assert not flow.crm.parked[pid].requalify


def test_requalification_flag_is_typed_and_survives_store_and_replay(tmp_path):
    flow = parked_lead()
    note = dict(prospectId=flow.prospect("note@cafe.example"), reason="requalify: see notes")
    flow.run("park", note, "2027-02-01 10:02")
    assert [p.requalify for p in flow.crm.parked.values()] == [True, False]
    store = Store(tmp_path)
    for revision, entry in enumerate(flow.ledger.values()):
        store.execute(revision, entry.command)
    saved = store.read()
    assert saved.crm == flow.crm == rebuild(saved.ledger.values())
    earlier = dict(reason="Imported", until="2027-02-01", at=local(START).isoformat())
    assert decode(Parked, earlier) == Parked("Imported", local(START).date(), local(START))


def test_deferrals_leave_before_burst_quota_and_domain_limits():
    flow = configured(GATED)
    flow.sync(START)
    ids = [flow.prospect(f"b{n}@company{n % 2}.example") for n in range(8)]
    for n, pid in enumerate(ids):
        changes = dict(budget="documented", access="generic") if n < 4 else dict(need="partial")
        study(flow, pid, START, **changes)
    ratings = [
        score(RULES.dossier, RULES.registry, p, p.dossier).score
        for p in map(flow.crm.prospects.get, ids)
    ]
    assert min(ratings[:4]) > max(ratings[4:]) >= RULES.dossier.a_from
    data = queue(flow, START)
    assert data["sendableNow"] == 4
    assert sorted(row["prospectId"] for row in data["newContacts"]) == sorted(ids[4:])
    assert data["deferred"]["firstContact"]["counts"] == {"research": 4}
    assert data["toResearch"] == []
    study(flow, ids[0], "2027-02-01 10:01")
    assert queue(flow, "2027-02-01 10:01")["newContacts"][0]["prospectId"] == ids[0]


def test_counts_are_never_truncated_and_the_sample_moves_each_day():
    flow = Flow()
    ids = [flow.prospect(f"b{n}@company{n}.example") for n in range(20)]
    parks = [
        dict(prospectId=pid, reason="Imported", until="2027-02-01", requalify=True) for pid in ids
    ]
    flow.run("park_batch", dict(parks=parks), START)
    new = flow.prospect("new@fresh.example")
    monday, tuesday = queue(flow, START), queue(flow, "2027-02-02 10:00")
    for data in (monday, tuesday):
        view = data["deferred"]["firstContact"]
        assert view["counts"] == {"requalify": 20} and len(view["sample"]) == SAMPLE
        assert {row["prospectId"] for row in view["sample"]} <= set(ids)
        assert [row["prospectId"] for row in data["toResearch"]] == [new]
    assert (
        monday["deferred"]["firstContact"]["sample"]
        != tuesday["deferred"]["firstContact"]["sample"]
    )


def test_deferrals_alone_give_the_lanes_no_work(tmp_path):
    flow = configured(GATED)
    pid = flow.prospect(BUYER)
    study(flow, pid, START, access="generic")
    saturday = "2027-02-06 10:00"
    data = queue(flow, saturday)
    assert data["deferred"]["firstContact"]["counts"] == {"research": 1}
    assert not data["hasWork"]
    path = tmp_path / "queue.json"
    path.write_text(json.dumps(data))
    assert choose_lane(load_queue(path)) is None
    without = {key: value for key, value in data.items() if key != "deferred"}
    assert summarize(data) == summarize(without)
    assert all(
        fingerprint(summarize(data), lane) == fingerprint(summarize(without), lane) for lane in Lane
    )


def test_deferred_follow_ups_do_not_take_the_slots_of_the_ones_that_continue():
    flow = configured(GATED)
    ids = [flow.prospect(f"b@company{n}.example") for n in range(8)]
    for n, pid in enumerate(ids):
        when = (local(START) + timedelta(minutes=20 * n)).isoformat()
        flow.send(f"first{n}", pid, f"b@company{n}.example", 1, when)
    for n, pid in enumerate(ids):
        study(flow, pid, DUE, timing="later" if n < 4 else "now", budget="unknown")
    flow.sync(DUE)
    data = queue(flow)
    assert data["sendableNow"] == 4
    assert data["deferred"]["followUp"]["counts"] == {"timing": 4}
    assert sorted(row["prospectId"] for row in data["followUps"]) == sorted(ids[4:])


def stuck(flow, when):
    return [(row["prospectId"], row["hold"]) for row in queue(flow, when)["toResearch"]]


def test_a_hold_after_an_event_is_offered_until_a_later_dossier():
    flow = begun()
    assert queue(flow)["toResearch"] == []
    fail_second(flow)
    data = queue(flow)
    assert stuck(flow, DUE) == [(flow.buyer, "failed_attempt")]
    assert choose_lane(summarize(data)) is Lane.RESEARCH
    assert data["deferred"]["followUp"]["counts"] == {"failed_attempt": 1}
    # Time alone lifts nothing.
    assert stuck(flow, "2027-05-05 10:00") == [(flow.buyer, "failed_attempt")]
    study(flow, flow.buyer, LATER)
    data = queue(flow, LATER)
    assert data["toResearch"] == []
    assert [row["prospectId"] for row in data["followUps"]] == [flow.buyer]


@pytest.mark.parametrize(
    ("changes", "reason"), [({"timing": "later"}, "timing"), ({"access": "generic"}, "contact")]
)
def test_a_held_dossier_is_offered_only_once_it_has_expired(changes, reason):
    flow = begun(GATED)
    study(flow, flow.buyer, DUE, **changes)
    assert queue(flow)["deferred"]["followUp"]["counts"] == {reason: 1}
    assert stuck(flow, DUE) == []
    expired = local(DUE) + GATED.dossier.max_age
    while not GATED.profile.calendar.in_send_window(expired):
        expired += timedelta(days=1)
    when = expired.isoformat()
    assert stuck(flow, when) == [(flow.buyer, reason)]
    study(flow, flow.buyer, when, **changes)
    flow.sync(when)
    assert stuck(flow, when) == [] and queue(flow, when)["followUps"] == []
    study(flow, flow.buyer, when)
    assert queue(flow, when)["followUps"]


@pytest.mark.parametrize("closed", ["opt_out", "refusal", "bounce", "reply", "parked"])
def test_a_hold_is_not_offered_when_something_else_stops_the_prospect(closed):
    flow = begun()
    fail_second(flow)
    assert stuck(flow, DUE)
    if closed == "parked":
        flow.run("park", dict(prospectId=flow.buyer, reason="Closed", until="2027-03-01"), DUE)
    elif closed == "bounce":
        ingest(
            flow,
            "bounce",
            "mailer-daemon@acme.example",
            subject="Undelivered Mail Returned to Sender",
            body=f"550 5.1.1 {BUYER} user unknown",
            deliveryStatus=[{"recipient": BUYER, "status": "5.1.1"}],
        )
    else:
        bodies = dict(
            opt_out="unsubscribe", refusal="Grazie, non siamo interessati.", reply="Can we talk?"
        )
        assert ingest(flow, "answer", body=bodies[closed])["category"] == closed
    assert stuck(flow, LATER) == []


def test_holds_leave_room_for_new_research():
    flow = configured(GATED)
    held = [flow.prospect(f"b{n}@company{n}.example") for n in range(12)]
    for n, pid in enumerate(held):
        when = (local(START) + timedelta(minutes=20 * n)).isoformat()
        flow.send(f"o{n}", pid, f"b{n}@company{n}.example", 1, when)
        study(flow, pid, when, access="generic")
    new = [flow.prospect(f"new{n}@fresh{n}.example") for n in range(12)]
    when = local("2027-02-02 10:00") + RULES.dossier.max_age
    while not RULES.profile.calendar.in_send_window(when):
        when += timedelta(days=1)
    rows = queue(flow, when.isoformat())["toResearch"]
    assert len(rows) == 20
    assert [("hold" in row) for row in rows] == [True] * 10 + [False] * 10
    assert {row["prospectId"] for row in rows} <= {*held, *new}


def test_the_last_study_of_the_day_goes_to_a_hold():
    flow = begun(STRICT)
    fail_second(flow)
    for n in range(59):
        study(flow, flow.prospect(f"d{n}@done{n}.example"), DUE, access="generic")
    flow.prospect("new@fresh.example")
    (row,) = queue(flow)["toResearch"]
    assert row["prospectId"] == flow.buyer and row["hold"] == "failed_attempt"


def test_a_later_dossier_lifts_a_hold_from_mail_dated_ahead():
    flow = answered_automatically(threadId=THREAD, at="2030-01-01T10:00:00+00:00")
    assert stuck(flow, LATER) == [(flow.buyer, "auto_reply")]
    study(flow, flow.buyer, LATER)
    assert stuck(flow, LATER) == []
    assert [row["prospectId"] for row in queue(flow, LATER)["followUps"]] == [flow.buyer]
