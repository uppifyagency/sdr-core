"""Eleven conversation replays through the real ledger, queue and send commands."""

import pytest
from test_sequence import AGENT, BUYER, Flow, local
from test_sequence_integration import DUE, START, bounce, ingest, started, view

from sdr_core.core.codec import decode, encode
from sdr_core.core.commands import CommandRejected, rebuild
from sdr_core.core.model import CrmState
from sdr_core.core.queue import build_queue

COLLEAGUE = "manager@acme.example"
THREAD = "T-first"
TUESDAY = "2027-02-02 10:00"
WEDNESDAY = "2027-02-03 10:00"
MONTH_LATER = "2027-03-04 10:00"
QUESTION = "Could you send us the delivery schedule?"
STOP = "Please unsubscribe."


def replay(flow):
    assert rebuild(flow.ledger.values()) == flow.crm == decode(CrmState, encode(flow.crm))


def queue(flow, when=DUE):
    replay(flow)
    return build_queue(flow.crm, flow.crm.operations, local(when)).as_json()


def answer(flow, key, to=BUYER, outreach="answer"):
    return flow.run(
        "prepare_reply",
        dict(
            outreachId=outreach,
            prospectId=flow.buyer,
            to=to,
            messageId=key,
            body="The survey takes one morning. Which room would you like to start with?",
        ),
        DUE,
    )


def accept(flow, outreach, when=DUE, thread=THREAD):
    flow.reserve(outreach, when)
    result = flow.outcome(
        outreach,
        "sent",
        when,
        dict(providerId=f"receipt-{outreach}", acceptedAt=local(when).isoformat(), threadId=thread),
    )
    replay(flow)
    assert flow.crm.outbox[outreach].receipt.thread_id == thread
    return result


def test_s1_follow_up_keeps_off_thread_receipt():
    flow = started()
    flow.sync(DUE)
    assert flow.prepare("second", flow.buyer, BUYER, 2, DUE)["threadId"] == THREAD
    assert accept(flow, "second", thread="other")["offThread"]


def test_s2_reply_keeps_off_thread_receipt_and_moves_deal_to_waiting():
    flow = started()
    ingest(flow, "inquiry", body=QUESTION, threadId=THREAD, when=WEDNESDAY)
    flow.sync(DUE)
    assert answer(flow, "inquiry")["threadId"] == THREAD
    assert accept(flow, "answer", thread="new-thread")["offThread"]
    assert flow.crm.deals[flow.buyer].next_action.assignee == "prospect"


def assert_halted(flow, sender, body):
    flow.sync(DUE)
    work = queue(flow)
    assert not work["followUps"] and not work["deals"]["reminders"]
    agent = [r for r in work["replies"] if r["state"] == "agent"]
    if body == QUESTION:
        deal = flow.crm.deals[flow.buyer]
        assert deal.stage == "discovery" and deal.next_action.assignee == "agent"
        assert [r["email"] for r in agent] == [sender]
        assert not flow.crm.suppressions
    else:
        assert not agent
        assert set(flow.crm.suppressions) == {sender}
        assert flow.crm.suppressions[sender].reason == "opt_out"
    with pytest.raises(CommandRejected):
        flow.prepare("second", flow.buyer, BUYER, 2, DUE)


@pytest.mark.parametrize("body", [QUESTION, STOP])
def test_s3_colleague_halts_original_recipient_sequence(body):
    flow = started()
    ingest(flow, "inquiry", COLLEAGUE, body, WEDNESDAY, threadId=THREAD)
    assert view(flow).status == "replied"
    assert_halted(flow, COLLEAGUE, body)


@pytest.mark.parametrize(
    "sender,body,resumed",
    [
        (COLLEAGUE, QUESTION, True),
        (COLLEAGUE, QUESTION, False),
        (COLLEAGUE, STOP, True),
        (COLLEAGUE, STOP, False),
        (BUYER, STOP, True),
    ],
)
def test_s4_history_cannot_skip_a_thread_stop(sender, body, resumed):
    flow = Flow()
    flow.buyer = flow.prospect(BUYER)
    ingest(
        flow,
        "old",
        AGENT,
        "A new dining space",
        START,
        direction="outbound",
        to=[BUYER],
        subject="Dining space",
        threadId=THREAD,
        inReplyTo=None,
    )
    resume = dict(prospectId=flow.buyer, messageId="old", outreachId="history")
    if resumed:
        flow.run("resume_history", resume, TUESDAY)
        assert view(flow).status == "active"
    ingest(flow, "reply", sender, body, WEDNESDAY, threadId=THREAD, inReplyTo="old")
    if resumed:
        assert view(flow).status == "replied"
    else:
        with pytest.raises(CommandRejected):
            flow.run("resume_history", resume, DUE)
        assert view(flow) is None
        history = queue(flow)["historicalFollowUps"]
        assert [row["messageId"] for row in history] == (["old"] if body == STOP else [])
    assert_halted(flow, sender, body)


def assert_second_due(flow, when):
    assert view(flow).status == "active"
    work = queue(flow, when)
    assert not work["replies"] and not work["deals"]["reminders"]
    assert [(row["prospectId"], row["step"]) for row in work["followUps"]] == [(flow.buyer, 2)]
    flow.prepare("second", flow.buyer, BUYER, 2, when)
    assert accept(flow, "second", when)["status"] == "sent"


@pytest.mark.parametrize("when", [DUE, MONTH_LATER])
def test_s5_single_soft_bounce_keeps_next_step(when):
    flow = started()
    assert bounce(flow, "soft", BUYER, "4.2.2", TUESDAY)["category"] == "soft_bounce"
    flow.sync(when)
    assert_second_due(flow, when)


@pytest.mark.parametrize("when", [DUE, MONTH_LATER])
@pytest.mark.parametrize(
    "subject,category",
    [("February newsletter", "non_commercial"), ("Office hours", "needs_review")],
)
def test_s6_review_unrelated_mail_before_continuing(subject, category, when):
    flow = started()
    event = ingest(
        flow,
        "notice",
        body="The reception desk closes at noon.",
        when=TUESDAY,
        inReplyTo=None,
        threadId="other",
        subject=subject,
    )
    assert event["category"] == category
    flow.sync(DUE)
    work = queue(flow)
    assert [r["id"] for r in work["replies"]] == ["notice"]
    assert not work["followUps"] and not flow.crm.deals
    with pytest.raises(CommandRejected):
        flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    flow.run(
        "resolve_non_commercial",
        dict(messageId="notice", evidence="Office hours notice unrelated to this request"),
        DUE,
    )
    flow.sync(when)
    assert_second_due(flow, when)


def test_s7_forty_minutes_after_sync_is_inside_profile_freshness():
    flow = started()
    flow.sync(DUE)
    assert_second_due(flow, "2027-02-05 10:40")


def test_s8_out_of_office_does_not_halt_follow_up():
    flow = started()
    automatic = ingest(
        flow,
        "away",
        body="Out of office until next week.",
        when=TUESDAY,
        headers={"Auto-Submitted": "auto-replied"},
        threadId=THREAD,
    )
    assert automatic["category"] == "auto_reply"
    flow.sync(DUE)
    assert_second_due(flow, DUE)


def test_s9_reply_goes_to_actual_colleague_not_contact_on_file():
    flow = started()
    ingest(flow, "inquiry", COLLEAGUE, QUESTION, WEDNESDAY, threadId=THREAD)
    flow.sync(DUE)
    assert queue(flow)["replies"][0]["email"] == COLLEAGUE
    with pytest.raises(CommandRejected):
        answer(flow, "inquiry", BUYER, "wrong")
    answer(flow, "inquiry", COLLEAGUE)
    accept(flow, "answer")
    assert flow.crm.outbox["answer"].to == COLLEAGUE


@pytest.mark.parametrize(
    "body,reason", [(STOP, "opt_out"), ("Not interested.", "refusal")], ids=["s10", "s11"]
)
def test_s10_s11_reconsideration_requires_release_before_answer(body, reason):
    flow = started()
    ingest(flow, "stop", body=body, when=TUESDAY, threadId=THREAD)
    ingest(flow, "again", body=QUESTION, when=WEDNESDAY, threadId=THREAD)
    flow.sync(DUE)
    assert flow.crm.suppressions[BUYER].reason == reason
    assert flow.crm.deals[flow.buyer].reply_to == "again"
    assert "again" in {r["id"] for r in queue(flow)["replies"]}
    with pytest.raises(CommandRejected, match="suppressed"):
        answer(flow, "again")
    release = dict(address=BUYER, evidence="The buyer requested the schedule in a later reply.")
    if reason == "opt_out":
        with pytest.raises(CommandRejected, match="message_id"):
            flow.run("release_recipient", release, DUE)
        release["messageId"] = "again"
    flow.run("release_recipient", release, DUE)
    answer(flow, "again")
    accept(flow, "answer")
    assert view(flow).status == "replied"


def test_a_receipt_on_the_thread_of_another_prospect_is_refused():
    flow = started()
    other = flow.prospect("chef@other.example")
    flow.prepare("other", other, "chef@other.example", 1, DUE)
    flow.sync(DUE)
    flow.reserve("other", DUE)
    receipt = dict(providerId="G-other", acceptedAt=local(DUE).isoformat(), threadId=THREAD)
    with pytest.raises(CommandRejected, match=f"{THREAD} already carries first to prospect"):
        flow.outcome("other", "sent", DUE, receipt)
    flow.outcome("other", "sent", DUE, receipt | dict(threadId="T-other"))
    # A no in the first thread now reaches only the first prospect.
    ingest(flow, "no", body="Not interested.", threadId=THREAD, inReplyTo=None, when=MONTH_LATER)
    assert flow.crm.messages["no"].prospect_ids == (flow.buyer,)
    replay(flow)
