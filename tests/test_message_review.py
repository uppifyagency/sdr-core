"""What a person can say about a message: it was automatic, it speaks for nobody, it is a reply."""

import re
from dataclasses import replace

import pytest
from test_hold_per_prospect import COLLEAGUE, SECOND, offered, two_due, writes
from test_queue import snapshot
from test_sequence import BUYER, POLICY, RULES, rules_for
from test_sequence_integration import DUE, ingest, started, view
from test_statechart import QUESTION, THREAD, TUESDAY, WEDNESDAY, accept, answer

from sdr_core.core import activity
from sdr_core.core.codec import encode
from sdr_core.core.commands import CommandRejected, rebuild
from sdr_core.lanes.queue import ReplyState

OWNER = RULES.profile.mailboxes.owner
AWAY = "I am travelling until Monday."


def dismiss(flow, key, when=DUE, **fields):
    flow.run("resolve_non_commercial", dict(messageId=key, evidence="Read it", **fields), when)


def confirm(flow, key, when=DUE, **fields):
    payload = dict(messageId=key, evidence="They ask for a visit") | fields
    return flow.run("confirm_reply", payload, when)


@pytest.mark.parametrize("body", ["Not interested, thanks.", "Please unsubscribe."])
@pytest.mark.parametrize("sender", [SECOND, COLLEAGUE])
def test_a_colleagues_no_holds_the_prospect_until_a_person_reads_it(sender, body):
    flow = two_due()
    flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    writes(flow, sender, body=body)
    flow.sync(DUE)
    assert offered(flow) == {flow.other}
    (row,) = snapshot(flow, DUE).replies
    assert row.state == ReplyState.OWNER
    with pytest.raises(CommandRejected, match="waits for our reply"):
        flow.prepare("retry", flow.buyer, BUYER, 2, DUE)
    dismiss(flow, "mail")
    assert offered(flow) == {flow.buyer, flow.other}
    assert sender in flow.crm.suppressions  # the writer still gets nothing
    assert flow.crm == rebuild(flow.ledger.values())


def test_a_dismissed_automatic_message_never_releases_an_owner_hold():
    flow = started()
    ingest(flow, "away", body=AWAY, threadId=THREAD, when=WEDNESDAY)
    assert activity.index(flow.crm, RULES).replies
    dismiss(flow, "away", automatic=True)
    assert not activity.index(flow.crm, RULES).replies


def test_the_contacts_own_no_needs_no_review():
    flow = started()
    ingest(flow, "no", body="Not interested, thanks.", threadId=THREAD)
    flow.sync(DUE)
    assert not snapshot(flow, DUE).replies
    with pytest.raises(CommandRejected, match="may be dismissed"):
        dismiss(flow, "no")


def test_an_automatic_message_taken_for_a_reply_lets_the_sequence_go_on():
    flow = started()
    ingest(flow, "away", body=AWAY, threadId=THREAD, when=WEDNESDAY)
    flow.sync(DUE)
    assert flow.crm.deals and view(flow).status == "replied"
    with pytest.raises(CommandRejected, match="may be dismissed"):
        dismiss(flow, "away")
    dismiss(flow, "away", automatic=True)
    assert not flow.crm.deals and flow.crm.prospects[flow.buyer].stage == "contacted"
    assert offered(flow) == {flow.buyer}
    flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    assert flow.reserve("second", DUE)["status"] == "sending"
    assert flow.crm == rebuild(flow.ledger.values())
    # A changed profile reads every stored message again. The dismissed one stays dismissed.
    changed = rules_for(replace(POLICY, shared_domains=("webmail.test",)))
    flow.run("configure_operations", encode(changed), DUE)
    assert flow.crm.operations != RULES
    assert not flow.crm.deals


def test_an_automatic_message_in_a_moved_deal_goes_to_the_owner():
    flow = started()
    ingest(flow, "away", body=AWAY, threadId=THREAD, when=WEDNESDAY)
    flow.sync(DUE)
    for move in (dict(transition="handoff", action="Call them"), dict(transition="hand_back")):
        flow.run("update_deal", dict(prospectId=flow.buyer) | move, DUE)
    dismiss(flow, "away", automatic=True)
    assert flow.crm.deals[flow.buyer].next_action.assignee == "owner"


def test_mail_from_our_own_side_is_never_confirmed_as_a_reply():
    flow = started()
    ingest(flow, "ours", OWNER, body="", threadId=THREAD, when=WEDNESDAY)
    with pytest.raises(CommandRejected, match="may be confirmed"):
        confirm(flow, "ours", prospectId=flow.buyer)


def test_an_automatic_message_in_a_conversation_goes_to_the_owner():
    flow = started()
    ingest(flow, "human", body=QUESTION, threadId=THREAD, when=TUESDAY)
    ingest(flow, "away", body=AWAY, threadId=THREAD, when=WEDNESDAY)
    flow.sync(DUE)
    dismiss(flow, "away", automatic=True)
    deal = flow.crm.deals[flow.buyer]
    assert (deal.next_action.assignee, deal.reply_to) == ("owner", "human")
    later = flow.run("update_deal", dict(prospectId=flow.buyer, transition="hand_back"), DUE)
    assert later["deal"]["replyTo"] == "human"
    assert flow.crm.prospects[flow.buyer].stage == "replied"
    assert [r.id for r in snapshot(flow, DUE).replies] == ["human"]
    assert flow.crm == rebuild(flow.ledger.values())


def test_an_automatic_message_never_undoes_a_later_move():
    flow = started()
    ingest(flow, "away", body=AWAY, threadId=THREAD, when=WEDNESDAY)
    flow.sync(DUE)
    answer(flow, "away")
    flow.reserve("answer", DUE)
    with pytest.raises(CommandRejected, match="in flight"):
        dismiss(flow, "away", automatic=True)
    flow.crm = replace(flow.crm, outbox={"first": flow.crm.outbox["first"]})
    flow.run("update_deal", dict(prospectId=flow.buyer, transition="book_call"), DUE)
    # The answer we owed still comes first: the booking keeps it.
    assert flow.crm.deals[flow.buyer].next_action.assignee == "agent"
    dismiss(flow, "away", automatic=True)
    deal = flow.crm.deals[flow.buyer]
    assert (deal.stage, deal.next_action.assignee) == ("call_booked", "owner")


def test_a_dismissed_automatic_reply_does_not_end_the_owners_hold():
    flow = started()
    ingest(flow, "mine", OWNER, to=[BUYER], direction="outbound", when=TUESDAY)
    ingest(flow, "away", body=AWAY, threadId=THREAD, when=WEDNESDAY)
    flow.sync(DUE)
    dismiss(flow, "away", automatic=True)
    assert flow.crm.deals[flow.buyer].next_action.assignee == "owner"
    assert not offered(flow)


def test_a_message_under_review_can_be_confirmed_and_answered():
    flow = started()
    mail = dict(inReplyTo=None, subject="Dinner", body=QUESTION, threadId="T-new")
    assert ingest(flow, "unclear", when=WEDNESDAY, **mail)["category"] == "needs_review"
    flow.sync(DUE)
    assert confirm(flow, "unclear")["prospectId"] == flow.buyer
    (row,) = snapshot(flow, DUE).replies
    assert (row.id, row.state) == ("unclear", ReplyState.AGENT)
    assert flow.crm.prospects[flow.buyer].stage == "replied"
    # The same copy under another command changes nothing.
    again = dict(list(flow.ledger.values())[-3].command.payload)
    assert again["id"] == "unclear"
    flow.run("ingest_message", again, DUE)
    answer(flow, "unclear")
    accept(flow, "answer", thread="T-new")
    assert flow.crm.deals[flow.buyer].next_action.assignee == "prospect"


def test_a_colleagues_message_is_linked_by_the_person_who_confirms_it():
    flow = two_due()
    flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    writes(flow, COLLEAGUE, body=QUESTION, threadId="T-new")
    with pytest.raises(CommandRejected, match="name the prospect"):
        confirm(flow, "mail")
    with pytest.raises(CommandRejected, match="name the prospect"):
        confirm(flow, "mail", prospectId="P-unknown")
    confirm(flow, "mail", prospectId=flow.buyer)
    flow.sync(DUE)
    assert flow.crm.outbox["second"].status == "stopped"
    assert flow.crm.deals[flow.buyer].reply_to == "mail"
    assert offered(flow) == {flow.other}
    with pytest.raises(CommandRejected, match="may be confirmed"):
        confirm(flow, "mail")
    assert flow.crm == rebuild(flow.ledger.values())


def test_only_an_open_message_of_the_current_conversation_can_be_confirmed():
    flow = started()
    ingest(flow, "unclear", inReplyTo=None, subject="Dinner", when=TUESDAY)
    ingest(flow, "human", body=QUESTION, threadId=THREAD, when=WEDNESDAY)
    ingest(flow, "failure", "mailer-daemon@relay.test", subject="Dinner", when=WEDNESDAY)
    ingest(flow, "no", body="Not interested, thanks.", when=TUESDAY)
    with pytest.raises(CommandRejected, match="moved on"):
        confirm(flow, "unclear")
    for key in ("failure", "no", "first", "missing"):
        with pytest.raises(CommandRejected, match="may be confirmed"):
            confirm(flow, key, prospectId=flow.buyer)
    with pytest.raises(CommandRejected, match="may be confirmed"):
        confirm(flow, "unclear", evidence=" ")


def test_lost_accents_are_refused_in_steps_and_replies():
    flow = started()
    flow.sync(DUE)
    with pytest.raises(CommandRejected, match="accents are lost"):
        flow.prepare("second", flow.buyer, BUYER, 2, DUE, body="Una sala in citt?, grande.")
    ingest(flow, "human", body=QUESTION, threadId=THREAD)
    payload = dict(outreachId="a", prospectId=flow.buyer, messageId="human", to=BUYER)
    with pytest.raises(CommandRejected, match="accents are lost"):
        flow.run("prepare_reply", payload | dict(body="Le scrivo perch? non so."), DUE)


def test_a_replay_keeps_the_classification_recorded_on_arrival(monkeypatch):
    flow = started()
    ingest(flow, "human", body=QUESTION, threadId=THREAD, when=WEDNESDAY)
    before = flow.crm
    monkeypatch.setattr("sdr_core.core.inbound.OPT_OUT", re.compile("schedule"))
    assert rebuild(flow.ledger.values()) == before
