"""Offers the owner sends: who counts as the prospect, when the wait starts, who follows up."""

import json
from datetime import date

import pytest
from test_deal_progress import opened, sent_copy, update
from test_sequence import AGENT, BUYER, RULES, local
from test_sequence_integration import DUE, ingest
from test_statechart import COLLEAGUE, QUESTION, THREAD, WEDNESDAY, queue

from sdr_core.core.codec import encode
from sdr_core.core.commands import CommandRejected, rebuild
from sdr_core.core.conversation import read_message
from sdr_core.core.operations_profile import OperationsProfile, _digest
from sdr_core.core.report import report
from sdr_core.core.store import Snapshot
from sdr_core.profile import ProfileError, parse_profile

OWNER = RULES.profile.mailboxes.owner
READER = RULES.profile.mailboxes.read_only[0]
OFFER = "Here is our proposal for $800."
FIRST = "2027-02-10 10:00"
SECOND = "2027-02-17 10:00"


def rules(**deals):
    data = json.loads(RULES.document)
    data["profile"]["deals"] = deals
    document = json.dumps(data)
    return OperationsProfile(RULES.version, document, _digest(RULES.version, document))


def choose(flow, who, when=WEDNESDAY):
    flow.run("configure_operations", encode(rules(offer_follow_ups=who)), when)


def handed_off(who="owner"):
    flow = opened()
    if who == "agent":
        choose(flow, who)
    update(flow, "handoff", action="Prepare estimate")
    return flow


def mail(flow, key, when, read=None, sender=AGENT, to=(BUYER,), body=OFFER, **changes):
    payload = dict(
        id=key,
        sender=sender,
        direction="outbound" if sender == AGENT else "inbound",
        to=list(to),
        subject="Re: Dining room",
        body=body,
        at=local(when).isoformat(),
        threadId=THREAD,
    )
    return flow.run("ingest_message", payload | changes, read or when)


def deal(flow):
    return flow.crm.deals[flow.buyer]


def remind(flow, key, when, body):
    flow.run(
        "prepare_reply",
        dict(outreachId=key, prospectId=flow.buyer, to=BUYER, messageId="buyer", body=body),
        when,
    )
    flow.sync(when)
    flow.reserve(key, when)
    receipt = dict(providerId=f"G-{key}", acceptedAt=local(when).isoformat(), threadId=THREAD)
    flow.outcome(key, "sent", when, receipt)


def reminders(flow, when):
    return queue(flow, when)["deals"]["reminders"]


@pytest.mark.parametrize("sender,thread", [(AGENT, THREAD), (AGENT, None), (OWNER, THREAD)])
def test_an_offer_to_an_unlisted_address_that_wrote_a_linked_reply_is_recorded(thread, sender):
    flow = opened()
    ingest(flow, "inquiry", COLLEAGUE, QUESTION, WEDNESDAY, threadId=THREAD)
    update(flow, "handoff", action="Prepare estimate", when="2027-02-04 10:00")
    changes = {} if thread else dict(threadId=None, subject="Our proposal")
    result = mail(flow, "offer", DUE, sender=sender, to=[COLLEAGUE], **changes)
    assert result["ownerMail"] is True
    assert flow.crm.messages["offer"].prospect_ids == (flow.buyer,)
    assert deal(flow).stage == "offer" and deal(flow).offer_message_id == "offer"
    assert not deal(flow).pending_handoff
    assert flow.crm == rebuild(flow.ledger.values())


@pytest.mark.parametrize("to", [READER, "boss@acme.example"])
def test_a_forward_to_our_own_address_or_a_colleague_who_never_wrote_is_no_offer(to):
    flow = opened()
    # Old data linked a message from our read-only mailbox to the prospect.
    ingest(flow, "internal", READER, "See the thread below.", WEDNESDAY, threadId=THREAD)
    update(flow, "handoff", action="Prepare estimate", when="2027-02-04 10:00")
    mail(flow, "forward", DUE, to=[to])
    assert deal(flow).stage == "discovery" and deal(flow).pending_handoff
    assert not flow.crm.messages["forward"].owner_mail
    mail(flow, "elsewhere", DUE, to=[to], threadId=None, subject="Fwd: Dining room")
    assert not flow.crm.messages["elsewhere"].prospect_ids
    assert deal(flow).stage == "discovery"
    assert flow.crm == rebuild(flow.ledger.values())


@pytest.mark.parametrize("who", ["owner", "agent"])
def test_an_offer_read_three_days_late_counts_from_its_own_day(who):
    flow = handed_off(who)
    mail(flow, "offer", DUE, read=FIRST)
    action = deal(flow).next_action
    assert action.waiting_since == date(2027, 2, 5) and str(action.due) == "2027-02-10"
    assert action.assignee == ("owner" if who == "owner" else "prospect")
    assert len(reminders(flow, FIRST)) == (who == "agent")


def test_owner_choice_is_the_default_and_keeps_todays_behaviour():
    assert "deals" not in json.loads(RULES.document)["profile"]
    assert RULES.profile.deals.offer_follow_ups == "owner"
    flow = handed_off()
    sent_copy(flow, "offer", DUE, OFFER)
    action = deal(flow).next_action
    assert action.assignee == "owner" and action.action == "Follow up on the offer (1)"
    data = queue(flow, FIRST)
    assert not data["deals"]["reminders"]
    assert data["ownerPending"][0]["messageId"] == "offer"
    with pytest.raises(CommandRejected):
        remind(flow, "nudge", FIRST, "Did the proposal answer your question on delivery?")


def test_the_profile_rejects_an_unknown_choice():
    data = json.loads(RULES.document)["profile"]
    with pytest.raises(ProfileError, match=r'deals\.offer_follow_ups: must be "owner" or "agent"'):
        parse_profile(data | {"deals": {"offer_follow_ups": "both"}})
    with pytest.raises(ProfileError, match=r"deals\.reminders: unknown key"):
        parse_profile(data | {"deals": {"reminders": 2}})
    assert parse_profile(data | {"deals": {}}).deals.offer_follow_ups == "owner"


@pytest.mark.parametrize("sender", [AGENT, OWNER])
def test_the_agent_follows_up_from_the_offer_then_nurtures(sender):
    flow = handed_off("agent")
    cc = dict(cc=[AGENT]) if sender == OWNER else {}
    mail(flow, "offer", DUE, sender=sender, inReplyTo="buyer", **cc)
    action = deal(flow).next_action
    assert (action.assignee, action.nudge, str(action.due)) == ("prospect", 1, "2027-02-10")
    assert not reminders(flow, "2027-02-09 10:00")
    (row,) = reminders(flow, FIRST)
    assert row["offerMessageId"] == "offer" and row["replyTo"] == "buyer"
    assert row["stage"] == "offer" and row["kind"] == "nudge"
    snap = Snapshot(flow.revision, local(FIRST), flow.crm, flow.ledger)
    assert read_message(snap, row["offerMessageId"])["message"]["body"] == OFFER
    remind(flow, "nudge-1", FIRST, "Shall I hold the delivery slot in the proposal for you?")
    assert (deal(flow).next_action.nudge, str(deal(flow).next_action.due)) == (2, "2027-02-17")
    assert not reminders(flow, "2027-02-16 10:00")
    assert reminders(flow, SECOND)[0]["nudge"] == 2
    remind(flow, "nudge-2", SECOND, "The proposal stays valid until March if timing changes.")
    assert deal(flow).stage == "nurture"
    assert str(deal(flow).next_action.due) == "2027-05-18"
    assert not queue(flow, "2027-02-18 10:00")["replies"]
    assert reminders(flow, "2027-05-18 10:00")[0]["kind"] == "resume"
    assert flow.crm == rebuild(flow.ledger.values())


def test_a_late_first_follow_up_never_sends_twice_in_one_day():
    flow = handed_off("agent")
    mail(flow, "offer", DUE)
    remind(flow, "nudge-1", SECOND, "Shall I hold the delivery slot in the proposal for you?")
    assert str(deal(flow).next_action.due) == "2027-02-18"
    assert not reminders(flow, SECOND)


def test_a_manual_offer_waits_for_the_reply_owed_and_has_no_message():
    flow = opened()
    choose(flow, "agent")
    update(flow, "offer_sent")
    assert deal(flow).next_action.assignee == "agent"
    flow.sync(DUE)
    remind(flow, "answer", DUE, "The survey takes one morning. Which room would you start with?")
    action = deal(flow).next_action
    assert (action.assignee, str(action.due), action.nudge) == ("prospect", "2027-02-10", 1)
    assert reminders(flow, FIRST)[0]["offerMessageId"] is None


@pytest.mark.parametrize("body", ["Did you see it?", "Here is our proposal again for $750."])
def test_owner_mail_after_the_offer_takes_the_move(body):
    flow = handed_off("agent")
    mail(flow, "offer", DUE)
    mail(flow, "later", "2027-02-08 10:00", body=body)
    assert deal(flow).next_action.assignee == "owner"
    assert deal(flow).offered_at == local(DUE) and deal(flow).offer_message_id == "offer"
    assert not reminders(flow, FIRST)
    with pytest.raises(CommandRejected):
        remind(flow, "nudge", FIRST, "Shall I hold the delivery slot in the proposal for you?")


def test_a_blocked_recipient_turns_the_follow_up_into_an_owner_task():
    flow = handed_off("agent")
    mail(flow, "offer", DUE)
    flow.run(
        "suppress_recipient",
        dict(address=BUYER, reason="refusal", evidence="Asked by phone to stop email"),
        "2027-02-08 10:00",
    )
    data = queue(flow, FIRST)
    assert not data["deals"]["reminders"]
    (task,) = data["ownerPending"]
    assert task["messageId"] == "offer" and "blocked" in task["action"]
    assert task == report(flow.crm, flow.crm.operations.profile, local(FIRST))["ownerPending"][0]
    assert queue(flow, "2027-02-11 10:00")["ownerAlerts"][0]["prospectId"] == flow.buyer
    with pytest.raises(CommandRejected, match="suppressed"):
        remind(flow, "nudge", FIRST, "Shall I hold the delivery slot in the proposal for you?")


def test_switching_the_choice_moves_pending_follow_ups_both_ways():
    flow = handed_off("agent")
    mail(flow, "offer", DUE)
    first = deal(flow).next_action
    choose(flow, "owner", "2027-02-08 10:00")
    assert deal(flow).next_action.action == "Follow up on the offer (1)"
    choose(flow, "agent", "2027-02-08 11:00")
    assert deal(flow).next_action == first
    remind(flow, "nudge-1", FIRST, "Shall I hold the delivery slot in the proposal for you?")
    waiting = deal(flow).next_action
    choose(flow, "owner", "2027-02-11 10:00")
    task = deal(flow).next_action
    assert (task.assignee, task.action) == ("owner", "Follow up on the offer (2)")
    assert (task.waiting_since, task.nudge, task.due) == (date(2027, 2, 5), 2, waiting.due)
    assert not reminders(flow, SECOND)
    choose(flow, "owner", "2027-02-12 10:00")
    assert deal(flow).next_action == task
    choose(flow, "agent", "2027-02-12 11:00")
    assert deal(flow).next_action == waiting
    assert reminders(flow, SECOND)[0]["offerMessageId"] == "offer"
    assert flow.crm == rebuild(flow.ledger.values())
