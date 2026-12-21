from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from sdr_core.core.codec import decode, encode
from sdr_core.core.deals import Assignee, Deal, DealStage, due
from sdr_core.core.model import MessageId, ProspectId
from sdr_core.profile.calendar import BusinessCalendar, SendWindow

CAL = BusinessCalendar(
    ZoneInfo("Europe/Rome"),
    frozenset(range(5)),
    (),
    frozenset(),
    frozenset({date(2026, 3, 9)}),
    SendWindow(time(9), time(16)),
)
START = datetime(2026, 3, 5, 23, 30, tzinfo=UTC)  # Friday locally
DAY = timedelta(days=1)
MESSAGE = MessageId("m1")
PROSPECT = ProspectId("p1")
OPEN = Deal.inbound(MESSAGE, START, CAL)


def test_reminders_are_sorted_by_date_then_prospect_and_include_the_thread_anchor():
    deals = {
        ProspectId("z"): OPEN,
        PROSPECT: OPEN,
        ProspectId("a"): OPEN.handoff(START, CAL, "Call"),
    }
    assert not due(deals, START.date())
    reminders = due(deals, date(2026, 3, 10))
    assert [(r.prospect_id, r.kind, r.reply_to) for r in reminders] == [
        ("p1", "agent", MESSAGE),
        ("z", "agent", MESSAGE),
        ("a", "owner", MESSAGE),
    ]


def test_two_nudges_then_nurture_and_resume():
    waiting = OPEN.sent(START, CAL)
    assert waiting.next_action.due == date(2026, 3, 12)
    with pytest.raises(ValueError, match="not due"):
        waiting.sent(START + 5 * DAY, CAL)
    second = waiting.sent(START + 6 * DAY, CAL)
    (reminder,) = due({PROSPECT: second}, date(2026, 3, 19))
    assert (reminder.kind, reminder.nudge, reminder.due) == ("nudge", 2, date(2026, 3, 19))
    last = START + 13 * DAY
    cold = second.sent(last, CAL)
    assert cold.stage == DealStage.NURTURE
    assert cold.reason == "silence"
    with pytest.raises(ValueError, match="not due"):
        cold.sent(last + 89 * DAY, CAL)
    resume = last + 90 * DAY
    assert due({PROSPECT: cold}, CAL.local_date(resume))[0].kind == "resume"
    resumed = cold.sent(resume, CAL)
    assert resumed.stage == DealStage.DISCOVERY
    assert resumed.next_action.nudge == 1
    assert resumed.reason is None


def test_late_first_nudge_requires_another_workday_and_new_reply_resets_the_cycle():
    late = OPEN.sent(START, CAL).sent(START + 14 * DAY, CAL)
    assert late.next_action.due == date(2026, 3, 23)
    assert Deal.inbound(MESSAGE, START, CAL, late) is late
    fresh = Deal.inbound(MessageId("m2"), START + 15 * DAY, CAL, late)
    assert fresh.next_action.assignee == Assignee.AGENT
    assert fresh.next_action.nudge is None
    assert fresh.reply_to == "m2"


def test_owner_contact_wins_ties_and_only_a_newer_reply_returns_the_move():
    owner = Deal.owner_contact(START, CAL, OPEN)
    assert owner.next_action.due == date(2026, 3, 16)
    assert Deal.inbound(MESSAGE, START, CAL, owner) is owner
    with pytest.raises(ValueError, match="not due"):
        owner.sent(START + 30 * DAY, CAL)
    reply = Deal.inbound(MessageId("m2"), START + DAY, CAL, owner)
    assert reply.next_action.assignee == Assignee.AGENT
    assert Deal.owner_contact(START, CAL, reply) is reply


def test_handoff_call_and_offer():
    assigned = OPEN.handoff(START, CAL, "Discuss the proposal")
    assert assigned.next_action.due == date(2026, 3, 10)
    call = assigned.book_call(START, CAL)
    assert call.stage == DealStage.CALL_BOOKED
    assert call.next_action.assignee == Assignee.OWNER
    offer = call.offer_sent(START, CAL)
    assert offer.stage == DealStage.OFFER
    assert offer.next_action.assignee == Assignee.OWNER
    assert Deal.inbound(MessageId("m2"), START + DAY, CAL, offer).stage == DealStage.OFFER


def test_an_answer_before_the_call_leaves_the_call_to_the_owner():
    asked = Deal.inbound(MessageId("m2"), START + DAY, CAL, OPEN.book_call(START, CAL))
    assert asked.stage == DealStage.CALL_BOOKED
    assert asked.next_action.assignee == Assignee.AGENT
    answered = asked.sent(START + 2 * DAY, CAL)
    assert answered.stage == DealStage.CALL_BOOKED
    assert answered.next_action.assignee == Assignee.OWNER
    assert answered.next_action.due == date(2026, 3, 16)


def test_the_owner_hands_back_a_conversation_they_hold():
    back = OPEN.handoff(START, CAL, "Call").book_call(START, CAL).hand_back(START + DAY, CAL)
    assert (back.stage, back.reply_to) == (DealStage.CALL_BOOKED, MESSAGE)
    assert back.next_action.assignee == Assignee.AGENT
    assert back.next_action.due == CAL.local_date(START + DAY)
    for deal in (OPEN, OPEN.sent(START, CAL)):
        # The owner wrote outside the thread: their hold ends and the next move stays the same.
        back = deal.hand_back(START + DAY, CAL)
        assert back == replace(deal, handed_back_at=START + DAY)
    with pytest.raises(ValueError, match="handed back"):
        Deal.owner_contact(START, CAL).hand_back(START + DAY, CAL)


def test_close_requires_evidence_for_losses_and_cancels_reminders():
    with pytest.raises(ValueError, match="reason and evidence"):
        OPEN.close(START, DealStage.LOST, reason="opt_out")
    lost = OPEN.close(START, DealStage.LOST, reason="opt_out", evidence="m1")
    won = OPEN.close(START, DealStage.WON)
    assert not due({PROSPECT: lost, ProspectId("p2"): won}, date.max)
    assert Deal.owner_contact(START + DAY, CAL, won) is won
    assert Deal.inbound(MESSAGE, START, CAL, won) is won
    assert Deal.inbound(MessageId("m3"), START + DAY, CAL, won) is won
    assert Deal.inbound(MessageId("m3"), START + DAY, CAL, lost).stage == DealStage.DISCOVERY
    with pytest.raises(ValueError, match="closed"):
        lost.sent(START + DAY, CAL)
    with pytest.raises(ValueError, match="next action"):
        Deal(DealStage.OFFER, START, None)


def test_supplier_default_and_explicit_recall_bounds():
    cold = OPEN.nurture(START, CAL, "supplier")
    day = CAL.local_date(START)
    assert cold.next_action.due == day + 182 * DAY
    for invalid in (None, day, day + 731 * DAY):
        with pytest.raises(ValueError, match="resume date"):
            OPEN.nurture(START, CAL, "not_now", invalid)
    assert Deal.inbound(MessageId("m2"), START + DAY, CAL, cold).stage == DealStage.DISCOVERY


def _silent_cycle(deal, at):
    """Send both nudges of the current wait. Returns the deal and the time of the last send."""
    for _ in range(2):
        at = datetime.combine(deal.next_action.due, time(10), CAL.tz)
        deal = deal.sent(at, CAL)
    return deal, at


def test_after_two_resumptions_without_an_answer_the_deal_is_lost():
    deal, at = _silent_cycle(OPEN.sent(START, CAL), START)
    for resumes in (1, 2):
        assert (deal.stage, deal.reason) == (DealStage.NURTURE, "silence")
        at = datetime.combine(deal.next_action.due, time(10), CAL.tz)
        deal = deal.sent(at, CAL)
        assert deal.resumes == resumes
        deal, at = _silent_cycle(deal, at)
    assert (deal.stage, deal.reason, deal.next_action) == (DealStage.LOST, "silence", None)
    assert not due({PROSPECT: deal}, date.max)
    # A person who writes again opens it: the prospect or the owner.
    reply = Deal.inbound(MessageId("m9"), at + DAY, CAL, deal)
    assert (reply.stage, reply.next_action.assignee, reply.resumes) == ("discovery", "agent", 0)
    owner = Deal.owner_contact(at + DAY, CAL, deal)
    assert (owner.stage, owner.next_action.assignee) == ("discovery", "owner")
    assert Deal.owner_contact(at - DAY, CAL, deal) is deal
    refused = OPEN.close(START, DealStage.LOST, reason="refusal", evidence="m1")
    assert Deal.owner_contact(START + DAY, CAL, refused) is refused


def test_a_reply_after_a_resumption_starts_the_count_again():
    deal, _ = _silent_cycle(OPEN.sent(START, CAL), START)
    resumed = deal.sent(datetime.combine(deal.next_action.due, time(10), CAL.tz), CAL)
    assert resumed.resumes == 1
    asked = Deal.inbound(MessageId("m2"), resumed.at + DAY, CAL, resumed)
    assert asked.resumes == 0 and asked.sent(asked.at, CAL).resumes == 0


def test_a_reply_we_owe_goes_before_a_booked_call_or_an_offer():
    call = OPEN.book_call(START + DAY, CAL)
    assert (call.stage, call.next_action) == (DealStage.CALL_BOOKED, OPEN.next_action)
    answered = call.sent(START + DAY, CAL)
    assert answered.next_action.assignee == Assignee.OWNER
    offer = OPEN.offer_sent(START + DAY, CAL)
    assert (offer.stage, offer.next_action) == (DealStage.OFFER, OPEN.next_action)
    waiting = offer.sent(START + DAY, CAL)
    assert (waiting.stage, waiting.next_action.nudge) == (DealStage.OFFER, 1)
    # Nothing owed: the call and the offer move as before.
    assert waiting.book_call(START + 2 * DAY, CAL).next_action.assignee == Assignee.OWNER
    with pytest.raises(ValueError, match="already recorded"):
        waiting.offer_sent(START + 2 * DAY, CAL)


def test_mail_that_crossed_our_send_gives_the_agent_the_move():
    waiting = OPEN.sent(START + DAY, CAL)
    written = START + DAY - timedelta(minutes=5)
    crossed = Deal.inbound(MessageId("m2"), written, CAL, waiting, START + DAY + timedelta(hours=1))
    assert (crossed.reply_to, crossed.next_action.assignee) == ("m2", Assignee.AGENT)
    assert crossed.at == START + DAY + timedelta(hours=1)
    # Old mail found late, or mail read before our send, changes nothing.
    for seen in (written + 8 * DAY, START + DAY - timedelta(minutes=1)):
        assert Deal.inbound(MessageId("m2"), written, CAL, waiting, seen) is waiting
    # The owner's hold is not a send of ours.
    held = OPEN.handoff(START + DAY, CAL, "Call")
    assert Deal.inbound(MessageId("m2"), written, CAL, held, START + 2 * DAY) is held


def test_a_question_that_crossed_the_last_nudge_opens_the_deal_again():
    deal, at = _silent_cycle(OPEN.sent(START, CAL), START)
    for _ in range(2):
        deal = deal.sent(datetime.combine(deal.next_action.due, time(10), CAL.tz), CAL)
        deal, at = _silent_cycle(deal, at)
    assert deal.silent
    crossed = Deal.inbound(MessageId("m2"), at - timedelta(minutes=5), CAL, deal, at + DAY)
    assert (crossed.stage, crossed.reply_to) == (DealStage.DISCOVERY, "m2")


def test_a_deal_without_resumptions_encodes_as_before():
    assert "resumes" not in encode(OPEN.sent(START, CAL))
    deal, _ = _silent_cycle(OPEN.sent(START, CAL), START)
    resumed = deal.sent(datetime.combine(deal.next_action.due, time(10), CAL.tz), CAL)
    assert encode(resumed)["resumes"] == 1
    assert decode(Deal, encode(resumed)) == resumed


def test_a_no_replaces_a_loss_to_silence_and_closes_a_deal_it_crossed():
    deal, at = _silent_cycle(OPEN.sent(START, CAL), START)
    for _ in range(2):
        deal = deal.sent(datetime.combine(deal.next_action.due, time(10), CAL.tz), CAL)
        deal, at = _silent_cycle(deal, at)
    refused = deal.refused(at + DAY, "refusal", "m5")
    assert (refused.stage, refused.reason, refused.evidence) == ("lost", "refusal", "m5")
    assert Deal.owner_contact(at + 2 * DAY, CAL, refused) is refused
    waiting = OPEN.sent(START + DAY, CAL)
    written = START + DAY - timedelta(minutes=5)
    assert waiting.refused(written, "refusal", "m5") is waiting
    crossed = waiting.refused(written, "refusal", "m5", START + DAY + timedelta(hours=1))
    assert (crossed.stage, crossed.evidence) == ("lost", "m5")


def test_a_later_question_replaces_the_one_we_owe():
    owed = OPEN.book_call(START + DAY, CAL)
    newer = Deal.inbound(MessageId("m2"), START + DAY / 2, CAL, owed, owed_at=START)
    assert newer == replace(owed, reply_to="m2")
    assert Deal.inbound(MessageId("m0"), START - DAY, CAL, owed, owed_at=START) is owed
