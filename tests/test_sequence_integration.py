"""Cross-command checks for sending, classification and suppression."""

import pytest
from samples import research
from test_sequence import AGENT, BUYER, Flow, local

from sdr_core.core.codec import decode, encode
from sdr_core.core.commands import CommandRejected, apply, rebuild
from sdr_core.core.model import CrmState, EmailAddress
from sdr_core.core.queue import build_queue
from sdr_core.core.sequence import sequence_of

START = "2027-02-01 10:00"
DUE = "2027-02-05 10:00"
TAG = "buyer+news@acme.example"


def ingest(flow, key, sender=BUYER, body="Interested.", when=DUE, **changes):
    return flow.run(
        "ingest_message",
        dict(
            id=key,
            sender=sender,
            direction="inbound",
            to=[AGENT],
            subject="Re: Dining room",
            body=body,
            at=local(when).isoformat(),
            inReplyTo="first",
        )
        | changes,
        when,
    )


def started():
    flow = Flow()
    flow.buyer = flow.prospect(BUYER)
    flow.send("first", flow.buyer, BUYER, 1, START)
    return flow


def view(flow):
    return sequence_of(flow.crm, EmailAddress(BUYER))


@pytest.mark.parametrize(
    "sender,to", [(BUYER, BUYER), (TAG, BUYER), (BUYER, TAG), (TAG, "buyer+shop@acme.example")]
)
@pytest.mark.parametrize(
    "body,erasure", [("Unsubscribe!", False), ("Please delete my data from the directory.", True)]
)
def test_stop_blocks_prepare_and_reserve_including_aliases(sender, to, body, erasure):
    flow = Flow()
    pid = flow.prospect(to)
    prepared = flow.prepare("ready", pid, to, 1, START)
    original = list(flow.ledger.values())[-1].command
    flow.sync(DUE)
    assert ingest(flow, "stop", sender, body)["category"] == "opt_out"
    assert bool(flow.crm.erasure_tasks) == erasure
    assert flow.crm.outbox["ready"].status == "stopped"
    for key in ["ready", "another"]:
        with pytest.raises(CommandRejected, match="suppressed"):
            flow.prepare(key, pid, to, 1, DUE)
    with pytest.raises(CommandRejected, match="suppressed"):
        flow.reserve("ready", DUE)
    replay = apply(flow.crm, flow.ledger, original, len(flow.ledger) + 1)
    assert replay.replayed and replay.result == prepared
    assert not replay.crm.outbox["ready"].attempts
    assert replay.crm == rebuild(flow.ledger.values()) == decode(CrmState, encode(flow.crm))


def test_auto_reply_allows_reservation_and_human_reply_on_thread_stops_sequence():
    flow = started()
    flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    assert (
        ingest(flow, "auto", headers={"Auto-Submitted": "auto-replied"}, threadId="T-first")[
            "category"
        ]
        == "auto_reply"
    )
    assert view(flow).status == "active"
    flow.sync(DUE)
    flow.reserve("second", DUE, command_id="reserved")
    ingest(flow, "human", sender="other@acme.example", threadId="T-first")
    assert view(flow).status == "replied"
    assert flow.crm == rebuild(flow.ledger.values())


def bounce(flow, key, address, code, when=DUE, **changes):
    return ingest(
        flow,
        key,
        sender="mailer-daemon@relay.test",
        body="",
        when=when,
        deliveryStatus=[{"recipient": address, "status": code}],
        **changes,
    )


def test_hard_bounce_uses_recipient_not_daemon():
    flow = started()
    bounce(flow, "hard", BUYER, "5.1.1")
    assert view(flow).next_step is None
    with pytest.raises(CommandRejected, match="hard_bounce"):
        flow.prepare("second", flow.buyer, BUYER, 2, DUE)


NEW = "office@acme.example"


def replace_address(flow, *addresses, when=DUE):
    flow.run(
        "edit_prospect",
        dict(
            prospectId=flow.buyer,
            name="Acme",
            country="IT",
            segment="restaurants",
            contacts=[dict(email=address) for address in addresses],
        ),
        when,
    )


def bounced_rows(flow):
    data = build_queue(flow.crm, flow.crm.operations, local(DUE)).as_json()
    return [row["email"] for row in data["bouncedContacts"]]


def test_a_bounced_first_contact_is_listed_and_a_new_address_gets_its_own_first_step():
    flow = started()
    bounce(flow, "hard", BUYER, "5.1.1")
    flow.sync(DUE)
    assert bounced_rows(flow) == [BUYER]
    # The dead address is still on the record, so nothing starts again.
    replace_address(flow, NEW, BUYER)
    assert flow.crm.prospects[flow.buyer].stage == "contacted"
    assert bounced_rows(flow) == [BUYER]
    replace_address(flow, NEW)
    assert not bounced_rows(flow)
    assert flow.crm.prospects[flow.buyer].stage == "to_contact"
    (row,) = build_queue(flow.crm, flow.crm.operations, local(DUE)).as_json()["newContacts"]
    assert row["email"] == NEW
    # The first email never arrived, so the same text is not a repetition.
    flow.send("again", flow.buyer, NEW, 1, DUE, body=flow.crm.outbox["first"].body)
    assert flow.crm.prospects[flow.buyer].stage == "contacted"
    assert flow.crm == rebuild(flow.ledger.values())


def test_the_sent_copy_of_an_uncertain_step_is_not_mail_written_outside_the_crm():
    flow = started()
    flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    flow.sync(DUE)
    flow.reserve("second", DUE)
    flow.outcome("second", "unknown", DUE)
    ingest(flow, "copy", AGENT, direction="outbound", to=[BUYER], threadId="T-first")
    data = build_queue(flow.crm, flow.crm.operations, local(DUE)).as_json()
    assert data["uncertain"] == ["second"]
    assert data["stopped"]["followUp"] == {"in_flight": 1}


def test_a_parked_bounce_leaves_the_list_until_its_date():
    flow = started()
    bounce(flow, "hard", BUYER, "5.1.1")
    flow.run("park", dict(prospectId=flow.buyer, reason="No address found"), DUE)
    assert not bounced_rows(flow)


@pytest.mark.parametrize("sender", [BUYER, "manager@acme.example"])
def test_a_new_address_after_an_answer_or_a_delivered_step_starts_nothing(sender):
    flow = started()
    if sender == BUYER:
        replace_address(flow, NEW)  # step 1 arrived
        assert flow.crm.prospects[flow.buyer].stage == "contacted"
    else:
        bounce(flow, "hard", BUYER, "5.1.1")
        ingest(flow, "no", sender, "We are not interested.", threadId="T-first")
        replace_address(flow, NEW)
    with pytest.raises(CommandRejected, match="not eligible for a first step"):
        flow.prepare("again", flow.buyer, NEW, 1, DUE)


def test_temp_failure_stops_at_second_bounce_for_this_address_only():
    flow = started()
    bounce(flow, "one", BUYER, "4.2.2")
    bounce(flow, "other", "other@acme.example", "4.2.2", threadId="T-first")
    assert view(flow).status == "active"
    later = "2027-02-05 10:03"
    bounce(flow, "two", BUYER, "4.2.2", later)
    assert view(flow).stopped_at == local(later)
    with pytest.raises(CommandRejected, match="stopped"):
        flow.prepare("second", flow.buyer, BUYER, 2, later)
    assert flow.crm == rebuild(flow.ledger.values())


def test_outside_copy_ingested_after_prepare_blocks_reserve():
    flow = started()
    flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    ingest(flow, "G-first", AGENT, direction="outbound", to=[BUYER])
    assert view(flow).status == "active"
    ingest(flow, "manual", AGENT, direction="outbound", cc=[BUYER])
    assert view(flow).status == "out_of_crm"
    with pytest.raises(CommandRejected, match="out_of_crm"):
        flow.reserve("second", DUE)
    assert flow.crm == rebuild(flow.ledger.values())


def test_edit_and_research_survive_sending_and_replay():
    flow = Flow()
    pid = flow.prospect(BUYER)
    flow.run(
        "edit_prospect",
        dict(
            prospectId=pid,
            name="Cafe",
            country="IT",
            segment="restaurants",
            contacts=[{"email": BUYER}],
        ),
        START,
    )
    choices = dict(
        rooms="seen", need="uncovered", timing="now", budget="hint", access="decision_maker"
    )
    flow.run(
        "record_dossier", dict(prospectId=pid, research=encode(research()), choices=choices), START
    )
    flow.run(
        "record_prospecting",
        dict(
            day="2027-02-01",
            market="italy",
            region="Emilia-Romagna",
            prospectIds=[pid],
            evidence="Press",
        ),
        "2027-02-01 11:00",
    )
    flow.send("first", pid, BUYER, 1, "2027-02-01 11:00")
    assert flow.crm.prospects[pid].dossier and flow.crm.prospects[pid].name == "Cafe"
    assert flow.crm.prospecting and flow.crm.policy and flow.crm.mailbox_synced_at
    assert flow.crm == rebuild(flow.ledger.values()) == decode(CrmState, encode(flow.crm))


@pytest.mark.parametrize("body", ["Unsubscribe!", "Please delete my data from the directory."])
def test_reserve_replay_never_reopens_a_suppressed_attempt(body):
    flow = started()
    flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    flow.sync(DUE)
    result = flow.reserve("second", DUE, command_id="reserve-before-stop")
    ingest(flow, "stop", TAG, body)
    previous = flow.ledger["reserve-before-stop"].command
    replay = apply(flow.crm, flow.ledger, previous, len(flow.ledger) + 1)
    assert replay.replayed and replay.result == result and replay.crm == flow.crm
    with pytest.raises(CommandRejected, match="suppressed"):
        flow.reserve("second", DUE, command_id="new-reservation")
    assert len(flow.crm.outbox["second"].attempts) == 1
    assert flow.crm == rebuild(flow.ledger.values())


def test_removed_contact_cannot_be_reserved_from_old_preparation():
    flow = started()
    flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    flow.sync(DUE)
    flow.run(
        "edit_prospect",
        dict(prospectId=flow.buyer, name="Cafe", contacts=[{"email": "new@acme.example"}]),
        DUE,
    )
    with pytest.raises(CommandRejected, match="not a contact"):
        flow.reserve("second", DUE)


def test_human_reply_from_another_tag_without_thread_stops_repreparation():
    flow = Flow()
    address = "buyer+lead@acme.example"
    pid = flow.prospect(address)
    flow.send("first", pid, address, 1, START)
    flow.prepare("second", pid, address, 2, DUE)
    flow.sync(DUE)
    ingest(flow, "reply", TAG, inReplyTo="G-first")
    assert flow.crm.outbox["second"].status == "stopped"
    for key in ["second", "new"]:
        with pytest.raises(CommandRejected, match="stopped"):
            flow.prepare(key, pid, address, 2, DUE)
    with pytest.raises(CommandRejected, match="stopped"):
        flow.reserve("second", DUE)
    assert sequence_of(flow.crm, EmailAddress(address)).status == "replied"
    assert flow.crm == rebuild(flow.ledger.values())
