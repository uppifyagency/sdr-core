"""Profile-backed queue JSON, lane selection, admission and stale draft checks."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from test_sequence import AGENT, BUYER, EXAMPLE, POLICY, RULES, Flow, local, rules_for
from test_sequence_integration import DUE, START, ingest, started
from test_statechart import QUESTION, THREAD, TUESDAY, WEDNESDAY, accept, answer

from sdr_core.cli import main
from sdr_core.core.codec import encode
from sdr_core.core.commands import CommandRejected, rebuild
from sdr_core.core.model import CrmState
from sdr_core.core.queue import build_queue
from sdr_core.core.store import Store
from sdr_core.lanes.queue import Lane, ReplyState, choose_lane, fingerprint, load_queue


def snapshot(flow, when=START):
    return build_queue(flow.crm, RULES, local(when))


def draft():
    flow = Flow()
    flow.buyer = flow.prospect(BUYER)
    flow.prepare("draft", flow.buyer, BUYER, 1, START)
    flow.sync(START)
    return flow


def test_read_only_cli_for_unconfigured_example_and_real_store(tmp_path, capsys):
    args = ["queue", "--data-dir", str(tmp_path), "--profile", str(EXAMPLE)]
    assert main(args) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["sendableNow"] == 0 and not data["configured"]
    assert not list(tmp_path.iterdir())
    flow = draft()
    store = Store(tmp_path)
    for i, entry in enumerate(flow.ledger.values()):
        store.execute(i, entry.command)
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["configured"]
    assert flow.crm == store.read().crm == rebuild(store.read().ledger.values())


def test_first_contact_projection_and_scheduler_use_same_work(tmp_path):
    flow = draft()
    q = snapshot(flow)
    data = q.as_json()
    assert data["hasWork"] and data["sendableNow"] == 4
    assert q.new_contacts == (flow.buyer,)
    (row,) = data["newContacts"]
    assert row["preparedId"] == "draft" and row["notes"]["forWhom"]
    assert not {"hook", "angle", "whatTheyDo"} & row.keys()
    assert row["arms"] == {} and data["labels"] == RULES.profile.labels
    file = tmp_path / "queue.json"
    file.write_text(json.dumps(data))
    summary = load_queue(file)
    assert choose_lane(q) == choose_lane(summary) == Lane.OUTREACH
    assert all(fingerprint(q, lane) == fingerprint(summary, lane) for lane in Lane)
    assert not snapshot(flow, "2027-02-01 11:01").sendable_now
    assert not snapshot(flow, "2027-02-06 10:00").as_json()["hasWork"]


def test_prospecting_block_survives_queue_and_deal_commands():
    flow = draft()
    when = "2027-02-01 11:00"
    (block,) = snapshot(flow, when).as_json()["prospectingDue"]
    assert block["segment"] and block["market"] == "italy"
    payload = dict(
        day="2027-02-01",
        market="italy",
        region=block["nextRegion"],
        prospectIds=[flow.buyer],
        evidence="Press",
    )
    flow.run("record_prospecting", payload, when)
    assert not snapshot(flow, when).prospecting_due
    ingest(flow, "incoming", body=QUESTION, threadId=THREAD, when=TUESDAY)
    flow.run("update_deal", dict(prospectId=flow.buyer, transition="book_call"), WEDNESDAY)
    assert flow.crm.prospecting and flow.crm == rebuild(flow.ledger.values())


def test_owner_hold_automatic_reply_human_release_then_closed_precedence():
    flow = draft()
    other = flow.prospect("staff@other.test")
    flow.research(other, START)
    ingest(
        flow,
        "manual",
        RULES.profile.mailboxes.owner,
        direction="outbound",
        to=[BUYER],
        when=TUESDAY,
        threadId=THREAD,
    )
    ingest(
        flow, "auto", headers={"Auto-Submitted": "auto-replied"}, threadId=THREAD, when=WEDNESDAY
    )
    flow.sync(WEDNESDAY)
    assert snapshot(flow, WEDNESDAY).new_contacts == (other,)
    with pytest.raises(CommandRejected):
        flow.reserve("draft", WEDNESDAY)
    with pytest.raises(CommandRejected):
        flow.prepare("retry", flow.buyer, BUYER, 1, WEDNESDAY)
    ingest(flow, "human", body=QUESTION, threadId=THREAD)
    flow.sync(DUE)
    q = snapshot(flow, DUE)
    assert q.replies[0].state == ReplyState.AGENT
    assert choose_lane(q) == Lane.REPLIES
    answer(flow, "human")
    assert snapshot(flow, DUE).as_json()["replies"][0]["preparedId"] == "answer"
    for transition, state in [("handoff", ReplyState.OWNER), ("won", ReplyState.CLOSED)]:
        flow.run(
            "update_deal", dict(prospectId=flow.buyer, transition=transition, action="Call"), DUE
        )
        q = snapshot(flow, DUE)
        assert q.replies[0].state == state and not q.reminders
        assert choose_lane(q) == Lane.OUTREACH
        with pytest.raises(CommandRejected):
            flow.reserve("answer", DUE)
    assert flow.crm == rebuild(flow.ledger.values())


def test_agent_reminders_and_newer_reply_supersede_nudge():
    flow = started()
    ingest(flow, "human", body=QUESTION, threadId=THREAD, when=TUESDAY)
    flow.sync(DUE)
    answer(flow, "human")
    accept(flow, "answer")
    due = "2027-02-10 10:00"
    assert not snapshot(flow, DUE).reminders
    q = snapshot(flow, due)
    assert q.reminders == (flow.buyer,) and not q.replies
    assert q.as_json()["deals"]["reminders"][0]["nudge"] == 1
    flow.run(
        "prepare_reply",
        dict(
            outreachId="nudge",
            messageId="human",
            to=BUYER,
            prospectId=flow.buyer,
            body="Did the room layout arrive?",
        ),
        due,
    )
    assert snapshot(flow, due).as_json()["deals"]["reminders"][0]["preparedId"] == "nudge"
    ingest(flow, "new", body=QUESTION, threadId=THREAD, when=due)
    flow.sync(due)
    assert not snapshot(flow, due).reminders
    with pytest.raises(CommandRejected):
        flow.reserve("nudge", due)


NUDGE = "2027-02-10 10:00"
OWNER = RULES.profile.mailboxes.owner


def waiting():
    """We answered the buyer and the first reminder is due on NUDGE."""
    flow = started()
    ingest(flow, "human", body=QUESTION, threadId=THREAD, when=TUESDAY)
    flow.sync(DUE)
    answer(flow, "human")
    accept(flow, "answer")
    return flow


def remind(flow, key="nudge", when=NUDGE):
    return flow.run(
        "prepare_reply",
        dict(
            outreachId=key,
            messageId="human",
            to=BUYER,
            prospectId=flow.buyer,
            body="Did the room layout arrive?",
        ),
        when,
    )


def test_a_reminder_that_nobody_can_send_stays_visible_with_its_reason():
    flow = waiting()
    assert snapshot(flow, NUDGE).as_json()["deals"]["blocked"] == []
    flow.run("suppress_recipient", dict(address=BUYER, reason="refusal", evidence="Phone"), DUE)
    q = snapshot(flow, NUDGE)
    (row,) = q.as_json()["deals"]["blocked"]
    assert (row["prospectId"], row["kind"], row["reason"]) == (flow.buyer, "nudge", "suppressed")
    assert "suppressed" in row["detail"]
    assert choose_lane(q) != Lane.REPLIES  # it waits for a person, not for a run
    assert snapshot(flow, "2027-02-10 20:00").as_json()["deals"]["blocked"] == [row]


def test_a_reminder_without_a_received_message_is_listed_too():
    flow = started()
    ingest(flow, "call", OWNER, to=[BUYER], direction="outbound", inReplyTo=None, when=TUESDAY)
    flow.run("update_deal", dict(prospectId=flow.buyer, transition="offer_sent"), TUESDAY)
    (row,) = snapshot(flow, NUDGE).as_json()["deals"]["blocked"]
    assert (row["kind"], row["reason"]) == ("nudge", "no_message")


def test_no_reminder_while_a_colleague_may_have_answered():
    flow = waiting()
    remind(flow)
    flow.sync(NUDGE)
    assert snapshot(flow, NUDGE).reminders == (flow.buyer,)
    colleague = "chef@acme.example"
    ingest(flow, "other", colleague, inReplyTo=None, subject="Dinner", when=NUDGE)
    q = snapshot(flow, NUDGE)
    assert not q.reminders and q.as_json()["replies"][0]["holds"] == [flow.buyer]
    with pytest.raises(CommandRejected, match="before a reminder"):
        remind(flow, "again")
    with pytest.raises(CommandRejected, match="before a reminder"):
        flow.reserve("nudge", NUDGE)
    flow.run("resolve_non_commercial", dict(messageId="other", evidence="Supplier"), NUDGE)
    assert snapshot(flow, NUDGE).reminders == (flow.buyer,)
    assert flow.reserve("nudge", NUDGE)["status"] == "sending"
    assert flow.crm == rebuild(flow.ledger.values())


def deal_update(flow, transition, when=DUE, **fields):
    flow.run("update_deal", dict(prospectId=flow.buyer, transition=transition, **fields), when)


def test_a_customer_of_a_won_deal_reaches_the_owner_and_the_deal_stays_won():
    flow = waiting()
    deal_update(flow, "won")
    ingest(flow, "again", body=QUESTION, threadId=THREAD, when=NUDGE)
    assert flow.crm.deals[flow.buyer].stage == "won"
    q = snapshot(flow, NUDGE)
    (row,) = q.as_json()["replies"][1:]
    assert (row["id"], row["state"]) == ("again", "owner")
    assert not q.reminders and choose_lane(q) != Lane.REPLIES
    other = ingest(flow, "third", body=QUESTION, threadId=THREAD, when="2027-02-11 10:00")
    assert other["category"] == "reply"
    flow.run("resolve_non_commercial", dict(messageId="again", evidence="Done by phone"), NUDGE)
    later = "2027-02-12 10:00"
    assert [r.id for r in snapshot(flow, later).replies] == ["human", "third"]
    # The owner writes back from their own mailbox.
    ingest(flow, "mine", OWNER, to=[BUYER], direction="outbound", when=later)
    assert [r.id for r in snapshot(flow, later).replies] == ["human"]
    assert flow.crm == rebuild(flow.ledger.values())


@pytest.mark.parametrize("stage,state", [("won", ReplyState.OWNER), ("lost", ReplyState.AGENT)])
def test_unclear_mail_after_a_closed_deal_is_still_read(stage, state):
    flow = waiting()
    deal_update(flow, stage, reason="Budget", evidence="human")
    ingest(flow, "unclear", inReplyTo=None, subject="Dinner", when=NUDGE)
    assert snapshot(flow, NUDGE).replies[-1].state == state


OWNER_MAIL = {
    "in the thread, with the agent in copy": dict(to=[BUYER], cc=[AGENT], threadId=THREAD),
    "in a new thread": dict(to=[BUYER], cc=[AGENT], threadId="other", inReplyTo=None),
    "from the Sent folder": dict(to=[BUYER], direction="outbound"),
}


@pytest.mark.parametrize("mail", OWNER_MAIL.values(), ids=OWNER_MAIL)
def test_the_agent_answers_again_after_the_owner_hands_back(mail):
    flow = started()
    ingest(flow, "human", body=QUESTION, threadId=THREAD, when=TUESDAY)
    ingest(flow, "mine", OWNER, when=WEDNESDAY, **mail)
    flow.sync(DUE)
    assert snapshot(flow, DUE).replies[0].state == ReplyState.OWNER
    deal_update(flow, "hand_back")
    assert snapshot(flow, DUE).replies[0].state == ReplyState.AGENT
    answer(flow, "human")
    accept(flow, "answer")
    assert flow.crm.deals[flow.buyer].next_action.assignee == "prospect"
    flow.sync(NUDGE)
    later = snapshot(flow, NUDGE)
    assert "human" not in {r.id for r in later.replies}
    assert [r["kind"] for r in later.as_json()["deals"]["reminders"]] == ["nudge"]
    # A later mail from the owner takes the conversation again.
    ingest(flow, "more", OWNER, when=NUDGE, **mail)
    later = snapshot(flow, NUDGE)
    assert {r.state for r in later.replies} == {ReplyState.OWNER} and not later.reminders


def test_a_hand_back_answers_what_the_prospect_wrote_to_the_owner():
    flow = started()
    ingest(flow, "human", body=QUESTION, threadId=THREAD, when=TUESDAY)
    ingest(flow, "mine", OWNER, to=[BUYER], cc=[AGENT], threadId=THREAD, when=WEDNESDAY)
    ingest(flow, "private", body=QUESTION, to=[OWNER], threadId=THREAD, when=WEDNESDAY)
    flow.sync(DUE)
    deal_update(flow, "hand_back")
    assert flow.crm.deals[flow.buyer].reply_to == "private"
    answer(flow, "private")
    accept(flow, "answer")
    # A new question after the hand back keeps the earlier mail of the owner released.
    ingest(flow, "next", body=QUESTION, threadId=THREAD, when=NUDGE)
    assert flow.crm.deals[flow.buyer].handed_back_at
    flow.sync(NUDGE)
    assert [r.state for r in snapshot(flow, NUDGE).replies] == [ReplyState.AGENT]


def test_a_hand_back_still_waits_for_unread_mail_from_others():
    flow = started()
    ingest(flow, "human", body=QUESTION, threadId=THREAD, when=TUESDAY)
    ingest(flow, "unclear", "manager@acme.example", body="", threadId=THREAD, when=WEDNESDAY)
    ingest(flow, "mine", OWNER, to=[BUYER], cc=[AGENT], threadId=THREAD, when=WEDNESDAY)
    flow.sync(DUE)
    deal_update(flow, "hand_back")
    with pytest.raises(CommandRejected, match="review newer inbound"):
        answer(flow, "human")


def test_a_parked_deal_is_not_a_blocked_reminder():
    flow = started()
    ingest(flow, "human", body=QUESTION, threadId=THREAD, when=TUESDAY)
    flow.sync(DUE)
    answer(flow, "human")
    accept(flow, "answer")
    flow.run("park", dict(prospectId=flow.buyer, reason="On leave"), DUE)
    flow.sync(NUDGE)
    later = snapshot(flow, NUDGE)
    assert not later.reminders and later.as_json()["deals"]["blocked"] == []


def test_parked_dossier_and_expiry_cannot_be_bypassed():
    flow = draft()
    flow.run("park", dict(prospectId=flow.buyer, reason="On leave"), START)
    assert not snapshot(flow).new_contacts
    with pytest.raises(CommandRejected, match="parked"):
        flow.reserve("draft", START)
    with pytest.raises(CommandRejected, match="parked"):
        flow.prepare("draft", flow.buyer, BUYER, 1, START)
    expired = local(START) + RULES.dossier.max_age + timedelta(days=7)
    when = expired.isoformat()
    flow.sync(when)
    assert flow.buyer in snapshot(flow, when).to_research
    with pytest.raises(CommandRejected, match="research"):
        flow.reserve("draft", when)
    with pytest.raises(CommandRejected, match="research"):
        flow.prepare("retry", flow.buyer, BUYER, 1, when)


@pytest.mark.parametrize("status", ["ready", "sending", "unknown", "sent"])
def test_profile_change_stops_only_unreserved_work_and_rebuilds(status):
    flow = draft()
    if status != "ready":
        flow.reserve("draft", START)
    if status == "unknown":
        flow.outcome("draft", "unknown", START)
    if status == "sent":
        flow.outcome(
            "draft",
            "sent",
            START,
            dict(providerId="receipt", threadId=THREAD, acceptedAt=local(START).isoformat()),
        )
    previous = flow.crm.outbox["draft"]
    changed = rules_for(replace(POLICY, per_domain_daily=1))
    flow.run("configure_operations", encode(changed), START)
    with pytest.raises(CommandRejected, match="differs"):
        snapshot(flow)
    if status == "ready":
        assert flow.crm.outbox["draft"].status == "stopped"
        with pytest.raises(CommandRejected, match="stopped"):
            flow.reserve("draft", START)
    else:
        assert previous == flow.crm.outbox["draft"]
    assert flow.crm == rebuild(flow.ledger.values())


def test_inconsistent_profile_and_tampered_copy_fail_closed():
    flow = draft()
    original = flow.crm
    item = original.outbox["draft"]
    for crm in (
        replace(original, operations=None),
        replace(original, policy=replace(POLICY, per_domain_daily=100)),
        replace(original, outbox={"draft": replace(item, body="replacement")}),
    ):
        flow.crm = crm
        with pytest.raises(CommandRejected):
            flow.reserve("draft", START)
    assert not build_queue(CrmState(), RULES, local(START)).sendable_now


def test_declared_arm_is_required_and_invalidates_old_preparation():
    flow = draft()
    flow.run(
        "declare_experiment",
        dict(
            id="open",
            dimension="opening",
            variants=[dict(label=k, rule=v) for k, v in RULES.profile.labels["opening"].items()],
        ),
        START,
    )
    (row,) = snapshot(flow).as_json()["newContacts"]
    assert row["arms"]["opening"]["experiment"] == "open" and not row["preparedId"]
    with pytest.raises(CommandRejected, match="experiment"):
        flow.reserve("draft", START)
    flow.prepare("assigned", flow.buyer, BUYER, 1, START)
    assert flow.crm.outbox["assigned"].arms == {"open": "fact"}


def test_a_fresh_but_changed_dossier_invalidates_prepared_copy():
    flow = draft()
    later = "2027-02-01 10:03"
    flow.research(flow.buyer, later)
    assert snapshot(flow, later).as_json()["newContacts"][0]["preparedId"] is None
    with pytest.raises(CommandRejected, match="changed since preparation"):
        flow.reserve("draft", later)


def test_unknown_attempt_cannot_be_authorized_by_a_new_command():
    flow = draft()
    flow.reserve("draft", START)
    flow.outcome("draft", "unknown", START)
    with pytest.raises(CommandRejected, match="unknown delivery"):
        flow.reserve("draft", START)
    assert snapshot(flow).as_json()["uncertain"] == ["draft"]
    assert not snapshot(flow).new_contacts


@pytest.mark.parametrize("kind", ["direct", "nudge", "resume"])
def test_weekend_reservation_allows_direct_answers_only(kind):
    flow = started()
    ingest(flow, "human", body=QUESTION, threadId=THREAD, when=TUESDAY)
    if kind == "nudge":
        flow.sync(DUE)
        answer(flow, "human")
        accept(flow, "answer")
    if kind == "resume":
        flow.run(
            "update_deal",
            dict(
                prospectId=flow.buyer,
                transition="nurture",
                reason="renovation",
                resumeOn="2027-02-10",
            ),
            DUE,
        )
    saturday = "2027-02-13 03:00"
    flow.sync(saturday)
    flow.run(
        "prepare_reply",
        dict(
            outreachId="later",
            messageId="human",
            to=BUYER,
            prospectId=flow.buyer,
            body="Did the room layout arrive?",
        ),
        saturday,
    )
    assert not snapshot(flow, saturday).reminders
    if kind == "direct":
        assert flow.reserve("later", saturday)["status"] == "sending"
    else:
        with pytest.raises(CommandRejected, match="outside the send window"):
            flow.reserve("later", saturday)
        assert not flow.crm.outbox["later"].attempts


def test_old_preparation_must_be_reviewed_even_if_dossier_is_fresh():
    flow = draft()
    later = "2027-02-09 10:00"
    flow.sync(later)
    assert snapshot(flow, later).as_json()["newContacts"][0]["preparedId"] is None
    with pytest.raises(CommandRejected, match="expired"):
        flow.reserve("draft", later)


def test_an_assignment_to_an_unknown_variant_holds_only_its_prospect():
    flow = Flow()
    pid, other = flow.prospect(BUYER), flow.prospect("staff@other.example")
    flow.research(pid, START)
    flow.research(other, START)
    spec = dict(
        id="open",
        dimension="opening",
        variants=[
            dict(label="fact", rule="Open on a dated fact"),
            dict(label="ask", rule="Ask a short question first"),
        ],
        eligible=[pid, other],
    )
    flow.run("declare_experiment", spec, START)
    flow.sync(START)
    (item,) = flow.crm.experiments
    broken = replace(item.assignments[pid], label="removed")
    item = replace(item, assignments={**item.assignments, pid: broken})
    flow.crm = replace(flow.crm, experiments=(item,))
    data = snapshot(flow, START).as_json()
    assert [row["prospectId"] for row in data["newContacts"]] == [other]
    assert data["deferred"]["firstContact"]["counts"] == {"experiment": 1}
    # A new experiment on the same dimension assigns the prospect again.
    flow.run("declare_experiment", spec | dict(id="again"), START)
    rows = snapshot(flow, START).as_json()["newContacts"]
    assert {row["prospectId"] for row in rows} == {pid, other}


def test_a_question_that_crossed_our_reminder_is_answered_and_stops_the_next_one():
    flow = waiting()
    remind(flow)
    flow.sync(NUDGE)
    accept(flow, "nudge", NUDGE)
    # Written five minutes before the reminder went out, read half an hour after it.
    written = local("2027-02-10 09:55").isoformat()
    ingest(flow, "cross", body=QUESTION, threadId=THREAD, at=written, when="2027-02-10 10:30")
    flow.sync("2027-02-10 11:00")
    q = snapshot(flow, "2027-02-10 11:00")
    assert [(r.id, r.state) for r in q.replies if r.id == "cross"] == [("cross", ReplyState.AGENT)]
    assert not snapshot(flow, "2027-02-20 11:00").reminders
    assert flow.crm == rebuild(flow.ledger.values())


def test_a_prospect_who_never_answers_gets_two_resumptions_then_nothing():
    flow = waiting()
    kinds = []
    for i in range(20):
        deal = flow.crm.deals[flow.buyer]
        if not deal.next_action:
            break
        when = deal.next_action.due.isoformat() + " 10:00"
        flow.sync(when)
        kinds.append(snapshot(flow, when).as_json()["deals"]["reminders"][0]["kind"])
        remind(flow, f"n{i}", when)
        accept(flow, f"n{i}", when)
    assert kinds == ["nudge", "nudge", "resume"] * 2 + ["nudge", "nudge"]
    deal = flow.crm.deals[flow.buyer]
    assert (deal.stage, deal.reason) == ("lost", "silence")
    assert not snapshot(flow, "2029-01-08 10:00").reminders
    ingest(flow, "back", body=QUESTION, threadId=THREAD, when="2029-01-08 10:00")
    assert flow.crm.deals[flow.buyer].next_action.assignee == "agent"
    assert flow.crm == rebuild(flow.ledger.values())


@pytest.mark.parametrize("transition", ["offer_sent", "book_call"])
def test_an_open_question_stays_ours_when_the_owner_records_an_offer_or_a_call(transition):
    flow = started()
    ingest(flow, "human", body=QUESTION, threadId=THREAD, when=TUESDAY)
    deal_update(flow, transition)
    flow.sync(DUE)
    q = snapshot(flow, DUE)
    assert [(r.id, r.state) for r in q.replies] == [("human", ReplyState.AGENT)]
    answer(flow, "human")
    accept(flow, "answer")
    after = flow.crm.deals[flow.buyer].next_action.assignee
    assert after == ("prospect" if transition == "offer_sent" else "owner")


@pytest.mark.parametrize("transition", ["offer_sent", "book_call"])
def test_an_answer_already_on_its_way_is_not_owed_again(transition):
    flow = started()
    ingest(flow, "human", body=QUESTION, threadId=THREAD, when=TUESDAY)
    flow.sync(DUE)
    answer(flow, "human")
    flow.reserve("answer", DUE)
    flow.run("update_deal", dict(prospectId=flow.buyer, transition=transition), "2027-02-05 10:05")
    receipt = dict(providerId="G-answer", acceptedAt=local(DUE).isoformat(), threadId=THREAD)
    flow.outcome("answer", "sent", "2027-02-05 10:10", receipt)
    assert flow.crm.deals[flow.buyer].next_action.assignee != "agent"
    assert not [r for r in snapshot(flow, DUE).replies if r.state == ReplyState.AGENT]
    with pytest.raises(CommandRejected):
        answer(flow, "human", outreach="again")


def test_two_questions_that_crossed_our_reminder_leave_the_newer_one_to_answer():
    flow = waiting()
    remind(flow)
    flow.sync(NUDGE)
    accept(flow, "nudge", NUDGE)
    for key, written in (("c1", "2027-02-10 09:55"), ("c2", "2027-02-10 09:58")):
        at = local(written).isoformat()
        ingest(flow, key, body=QUESTION, threadId=THREAD, at=at, when="2027-02-10 10:30")
    flow.sync("2027-02-10 11:00")
    q = snapshot(flow, "2027-02-10 11:00")
    assert [(r.id, r.state) for r in q.replies if r.state == ReplyState.AGENT] == [
        ("c2", ReplyState.AGENT)
    ]
    reply = dict(outreachId="a2", messageId="c2", to=BUYER, prospectId=flow.buyer, body="Sure.")
    assert flow.run("prepare_reply", reply, "2027-02-10 11:00")["status"] == "ready"
    assert flow.crm == rebuild(flow.ledger.values())


def test_a_no_that_crossed_our_reminder_closes_the_deal():
    flow = waiting()
    remind(flow)
    flow.sync(NUDGE)
    accept(flow, "nudge", NUDGE)
    written = local("2027-02-10 09:55").isoformat()
    ingest(flow, "no", body="Not interested.", threadId=THREAD, at=written, when="2027-02-10 10:30")
    assert flow.crm.deals[flow.buyer].stage == "lost"
    assert not snapshot(flow, "2027-02-20 11:00").as_json()["deals"]["blocked"]
