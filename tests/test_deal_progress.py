"""Public commands, projections and historical ledgers for owner-led deals."""

import json
from dataclasses import replace

import pytest
from test_queue import snapshot
from test_sequence import AGENT, BUYER, RULES, local
from test_sequence_integration import DUE, ingest, started
from test_statechart import THREAD, TUESDAY, WEDNESDAY, answer

from sdr_core.core.codec import decode, encode
from sdr_core.core.commands import CommandRejected, apply, rebuild
from sdr_core.core.model import CrmState
from sdr_core.core.report import report, report_text
from sdr_core.core.store import Snapshot, Store

FACTS = {
    k: dict(value=v, quote=v, messageId="buyer")
    for k, v in {
        "need": "two desks",
        "timing": "by May",
        "decisionMaker": "I approve purchases",
        "budget": "up to 900",
    }.items()
}
BODY = (
    "We need two desks by May. I approve purchases up to 900. "
    "Please send a quote. Can we call?\n> old text"
)
REQUEST = dict(type="offer", quote="Please send a quote", messageId="buyer")
CALL = dict(type="call", quote="Can we call?", messageId="buyer")


def opened():
    flow = started()
    ingest(flow, "buyer", body=BODY, threadId=THREAD, when=TUESDAY)
    return flow


def update(flow, transition="qualify", when=WEDNESDAY, **fields):
    return flow.run(
        "update_deal", dict(prospectId=flow.buyer, transition=transition, **fields), when
    )


def sent_copy(flow, key, when, body):
    return ingest(
        flow, key, AGENT, body=body, when=when, direction="outbound", to=[BUYER], threadId=THREAD
    )


def test_four_fields_or_two_with_a_request_qualify_once():
    flow = opened()
    three = {k: v for k, v in FACTS.items() if k != "budget"}
    assert update(flow, qualification=three)["stage"] == "discovery"
    assert update(flow, qualification=FACTS)["stage"] == "qualified"
    update(flow, "book_call")
    assert update(flow, "cancel_call")["stage"] == "qualified"
    update(flow, "won", DUE)
    deal = flow.crm.deals[flow.buyer]
    assert deal.opportunity and deal.qualified_at == local(WEDNESDAY)
    assert flow.crm == decode(CrmState, encode(flow.crm)) == rebuild(flow.ledger.values())
    flow = opened()
    update(flow, request=REQUEST, qualification={"timing": FACTS["timing"]})
    with pytest.raises(CommandRejected, match="qualify"):
        update(flow, "handoff", action="Price it")
    result = update(flow, qualification={"need": FACTS["need"]})
    assert result["stage"] == "qualified"
    assert (
        result["missing"]
        == snapshot(flow, DUE).as_json()["replies"][0]["missing"]
        == ["decisionMaker", "budget", "resources"]
    )


@pytest.mark.parametrize(
    "change",
    [
        {"quote": "old text"},
        {"quote": "invented"},
        {"messageId": "unknown"},
        {"value": " "},
        {"quote": "x" * 301},
    ],
)
def test_bad_proof_rejects_the_whole_change(change):
    flow = opened()
    with pytest.raises(ValueError):
        update(flow, qualification={"need": FACTS["need"] | change}, request=REQUEST)
    assert not flow.crm.deals[flow.buyer].qualification


def test_confirm_reply_uses_the_same_qualification_and_call_needs_no_threshold():
    flow = started()
    ingest(
        flow, "buyer", inReplyTo=None, subject="Desks", threadId="T-new", body=BODY, when=TUESDAY
    )
    result = flow.run(
        "confirm_reply",
        dict(messageId="buyer", evidence="Asked for a call", request=CALL),
        WEDNESDAY,
    )
    assert result["stage"] == "discovery"
    update(flow, "handoff", action="Confirm their time")
    assert not snapshot(flow, WEDNESDAY).as_json()["ownerAlerts"]
    ingest(flow, "more", body="Is Friday open?", threadId=THREAD, when="2027-02-04 10:00")
    data = report(flow.crm, RULES.profile, local(DUE))
    assert len(data["ownerAlerts"]) == 1
    assert data["ownerAlerts"] == snapshot(flow, DUE).as_json()["ownerAlerts"]
    assert report_text(data, fresh=True).count("OVERDUE") == 1
    assert flow.crm == rebuild(flow.ledger.values())


def test_shared_offer_closes_handoff_once_and_follow_ups_are_internal():
    flow = opened()
    update(flow, "handoff", action="Prepare estimate")
    sent_copy(flow, "offer", DUE, "Here is our proposal for $800.")
    deal = flow.crm.deals[flow.buyer]
    assert deal.offered_at == local(DUE) and deal.offer_message_id == "offer"
    assert deal.stage == "offer" and not deal.pending_handoff
    assert str(deal.next_action.due) == "2027-02-10"
    with pytest.raises(ValueError, match="already recorded"):
        update(flow, "offer_sent", DUE)
    first = "2027-02-10 10:00"
    data = snapshot(flow, first).as_json()
    assert not data["deals"]["reminders"] and not data["ownerAlerts"]
    assert data["ownerPending"][0]["messageId"] == "offer"
    with pytest.raises(CommandRejected):
        answer(flow, "buyer")
    sent_copy(flow, "follow", first, "Any questions?")
    assert str(flow.crm.deals[flow.buyer].next_action.due) == "2027-02-17"
    sent_copy(flow, "last", "2027-02-17 10:00", "Here is our proposal again.")
    assert flow.crm.deals[flow.buyer].stage == "nurture"
    assert flow.crm == rebuild(flow.ledger.values())


def test_quoted_amount_and_a_receipted_copy_cannot_close_a_handoff_as_an_offer():
    flow = opened()
    update(flow, "handoff", action="Calculate price")
    sent_copy(flow, "G-first", DUE, "Here is our proposal for $800.")
    assert flow.crm.deals[flow.buyer].pending_handoff
    sent_copy(flow, "note", DUE, "I will check.\n> Here is our proposal for $800.")
    deal = flow.crm.deals[flow.buyer]
    assert not deal.pending_handoff and not deal.offered_at
    assert flow.crm == rebuild(flow.ledger.values())


@pytest.mark.parametrize("accepted", [True, False])
def test_sent_copy_waits_for_receipt_reconciliation(accepted):
    flow = opened()
    flow.sync(DUE)
    answer(flow, "buyer")
    flow.reserve("answer", DUE)
    sent_copy(flow, "copy", DUE, "Here is our proposal for $800.")
    assert flow.crm.messages["copy"].pending_owner_check
    receipt = dict(providerId="copy", acceptedAt=local(DUE).isoformat(), threadId=THREAD)
    flow.outcome("answer", "sent" if accepted else "failed", DUE, receipt if accepted else None)
    assert flow.crm.messages["copy"].owner_mail is not accepted
    assert (flow.crm.deals[flow.buyer].stage == "offer") is not accepted
    assert flow.crm == rebuild(flow.ledger.values())


def test_old_update_result_replays_without_new_fields_or_new_send_rights():
    flow = opened()
    update(flow, "handoff", action="Price it")
    update(flow, "offer_sent", DUE)
    entries = list(flow.ledger.values())
    for i in (-2, -1):
        entry = entries[i]
        historical = dict(entry.result["deal"])
        historical.pop("pendingHandoff", None)
        if i == -1:
            historical.pop("offeredAt")
            historical["nextAction"] = dict(
                historical["nextAction"], assignee="prospect", action="Await reply"
            )
        entries[i] = replace(entry, result={"deal": historical, "prospectId": flow.buyer})
        assert encode(rebuild(entries[: len(entries) + i + 1]).deals[flow.buyer]) == historical
    old = rebuild(entries)
    assert old.deals[flow.buyer].next_action.assignee == "prospect"
    last = entries[-1]
    result = apply(old, {last.command.command_id: last}, last.command, 99)
    assert result.replayed and result.result == last.result
    flow.crm = old
    assert not snapshot(flow, "2027-02-10 10:00").reminders
    with pytest.raises(CommandRejected, match="owner"):
        answer(flow, "buyer")


def test_free_text_import_is_archived_once(tmp_path):
    flow = opened()
    data = encode(Snapshot(crm=flow.crm))
    data["crm"]["deals"][flow.buyer]["qualification"] = {"need": "legacy"}
    store = Store(tmp_path)
    store.path.write_text(json.dumps({"schemaVersion": 1, **data}))
    restored = store.read()
    deal = restored.crm.deals[flow.buyer]
    assert deal.historical_qualification == {"need": "legacy"} and not deal.qualification
    store.path.write_text(json.dumps({"schemaVersion": 1, **encode(restored)}))
    assert store.read() == restored


def test_manual_offer_uses_the_same_calendar_and_owner_guard():
    flow = opened()
    update(flow, "handoff", action="Price it")
    update(flow, "offer_sent", DUE)
    deal = flow.crm.deals[flow.buyer]
    assert deal.next_action.assignee == "owner"
    assert str(deal.next_action.due) == "2027-02-10"
    assert not deal.pending_handoff
    assert flow.crm == rebuild(flow.ledger.values())


def test_qualification_cannot_use_another_prospects_words_or_release_a_block():
    flow = opened()
    other = flow.prospect("team@another.example")
    ingest(
        flow,
        "other",
        "team@another.example",
        body=BODY,
        threadId="T-other",
        inReplyTo=None,
        when=TUESDAY,
    )
    assert flow.crm.messages["other"].prospect_ids == (other,)
    with pytest.raises(CommandRejected, match="linked"):
        update(flow, request=CALL | {"messageId": "other"})
    flow.run(
        "suppress_recipient", dict(address=BUYER, reason="refusal", evidence="Phone"), WEDNESDAY
    )
    update(flow, qualification=FACTS, request=CALL)
    flow.sync(DUE)
    with pytest.raises(CommandRejected, match="suppressed"):
        answer(flow, "buyer")
    assert flow.crm == rebuild(flow.ledger.values())


def test_funnel_keeps_milestones_while_owner_alerts_follow_the_open_task():
    flow = opened()
    update(flow, qualification=FACTS)
    update(flow, "handoff", action="Prepare estimate")

    def snapshot_at(when):
        return report(flow.crm, RULES.profile, local(when))

    before = snapshot_at(DUE)
    assert before["deals"]["byStage"] == {"qualified": 1}
    assert before["funnel"]["qualified"] == 1
    assert before["funnel"]["offers"] == 0
    assert len(before["ownerAlerts"]) == 1
    assert before["firstContactsStalled"]
    text = report_text(before, fresh=True)
    assert "no first contacts" in text and "OVERDUE" in text
    sent_copy(flow, "estimate", DUE, "Here is our proposal for $800.")
    offered = snapshot_at(DUE)
    assert offered["deals"]["byStage"] == {"offer": 1}
    assert offered["funnel"]["qualified"] == offered["funnel"]["offers"] == 1
    assert not offered["ownerAlerts"]
    assert len(offered["ownerPending"]) == 1
    late = "2027-02-11 10:00"
    assert len(snapshot_at(late)["ownerAlerts"]) == 1
    update(flow, "won", late)
    closed = snapshot_at(late)
    assert closed["deals"]["byStage"] == {"won": 1}
    assert closed["funnel"] == dict.fromkeys(
        ("contacted", "replied", "interested", "qualified", "offers", "won"), 1
    )
    assert not closed["ownerPending"] and not closed["ownerAlerts"]
    text = report_text(closed, fresh=True)
    assert "cumulative qualified count" in text
    assert "currently in the qualified stage: 0" in text
    assert flow.crm == rebuild(flow.ledger.values())
