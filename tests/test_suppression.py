import itertools

import pytest
from drive import Crm

from sdr_core.core.model import (
    CommandRejected,
    EmailAddress,
    OutreachStatus,
    Reply,
)
from sdr_core.core.suppression import is_suppressed

BUYER = "buyer@acme.example"
READY, STOPPED = OutreachStatus.READY, OutreachStatus.STOPPED


def blocked(crm, address):
    return is_suppressed(crm.state, EmailAddress(address))


def test_a_manual_block_stops_every_ready_outreach_to_that_mailbox_only():
    crm = Crm()
    acme = crm.prospect(BUYER, "buyer+news@acme.example", "other@acme.example")
    crm.outreach("O1", acme, BUYER)
    crm.outreach("O2", acme, "buyer+news@acme.example", purpose=Reply("M-0"))
    crm.outreach("O3", acme, "other@acme.example")
    crm.suppress(BUYER, "refusal")
    assert [crm.status(key) for key in ("O1", "O2", "O3")] == [STOPPED, STOPPED, READY]


WEAKEST_FIRST = ["refusal", "opt_out", "hard_bounce"]


@pytest.mark.parametrize(("first", "second"), list(itertools.product(WEAKEST_FIRST, repeat=2)))
def test_a_block_never_steps_down(first, second):
    crm = Crm()
    crm.suppress(BUYER, first)
    result = crm.suppress(BUYER, second)
    strongest = WEAKEST_FIRST[max(WEAKEST_FIRST.index(first), WEAKEST_FIRST.index(second))]
    assert result["reason"] == strongest
    assert blocked(crm, BUYER) == strongest


@pytest.mark.parametrize(
    ("suppressed", "asked", "expected"),
    [
        (BUYER, BUYER, "opt_out"),
        (BUYER, "Buyer+Offers@ACME.example", "opt_out"),
        ("buyer+offers@acme.example", BUYER, "opt_out"),
        ("buyer+offers@acme.example", "buyer+other@acme.example", "opt_out"),
        (BUYER, "other@acme.example", None),
        (BUYER, "buyer@acme-group.example", None),
    ],
)
def test_suppression_covers_tag_variants_but_not_the_rest_of_the_domain(
    suppressed, asked, expected
):
    crm = Crm()
    crm.suppress(suppressed, "opt_out")
    assert blocked(crm, asked) == expected


@pytest.mark.parametrize("address", [BUYER, "buyer+crm@acme.example"])
def test_a_suppressed_address_cannot_come_back_as_a_prospect(address):
    crm = Crm()
    crm.suppress(BUYER, "refusal")
    with pytest.raises(CommandRejected, match="suppressed"):
        crm.prospect("ops@acme.example", address)
    assert crm.state.prospects == {}


def test_a_released_refusal_lets_the_address_back_in():
    crm = Crm()
    crm.suppress(BUYER, "refusal")
    assert crm.release(BUYER, "Phone call: asks for the price list.")["released"] == "refusal"
    assert blocked(crm, BUYER) is None
    crm.prospect(BUYER)
    assert crm.rebuilds()


@pytest.mark.parametrize(
    ("setup", "evidence", "message"),
    [
        (None, "Phone call.", "has no suppression"),
        ("hard_bounce", "Phone call.", "never released"),
        ("refusal", "   ", "evidence must not be blank"),
        ("opt_out", "Phone call.", "message_id is required"),
    ],
)
def test_releases_that_are_refused_say_which_rule_failed(setup, evidence, message):
    crm = Crm()
    if setup:
        crm.suppress(BUYER, setup)
    with pytest.raises(CommandRejected, match=message):
        crm.release(BUYER, evidence)
    assert blocked(crm, BUYER) == setup


def test_releasing_the_base_address_does_not_release_a_blocked_variant():
    crm = Crm()
    crm.suppress("buyer+crm@acme.example", "refusal")
    with pytest.raises(CommandRejected, match=r"\+tag variant of it is blocked \(refusal\)"):
        crm.release(BUYER)


def test_suppress_needs_evidence():
    with pytest.raises(CommandRejected, match="evidence"):
        Crm().suppress(BUYER, "refusal", evidence=" ")


def record_erasure(crm, address=BUYER, message_id=None, command_id=None):
    payload = {
        "address": address,
        "request": "Asked by phone to erase everything held about them.",
        "evidence": "Phone call with the owner.",
        "messageId": message_id,
    }
    return crm.run("record_erasure_request", payload, command_id=command_id)


def open_tasks(crm):
    return [task for task in crm.state.erasure_tasks.values() if task.closed_at is None]


def test_an_erasure_recorded_by_hand_blocks_and_opens_one_task_for_every_prospect():
    crm = Crm()
    first = crm.prospect(BUYER, name="Acme")
    second = crm.prospect("ops@acme.example", name="Acme Holding")
    crm.outreach("O1", first, BUYER)
    result = record_erasure(crm)
    assert result["reason"] == "opt_out"
    (task,) = open_tasks(crm)
    assert task.id == result["taskId"]
    assert task.prospect_ids == (first,)
    assert second not in task.prospect_ids
    assert crm.status("O1") is STOPPED


def test_an_erasure_for_an_unknown_address_does_not_create_a_prospect():
    crm = Crm()
    record_erasure(crm, "stranger@elsewhere.example")
    assert crm.state.prospects == {}
    (task,) = open_tasks(crm)
    assert task.prospect_ids == ()
    assert blocked(crm, "stranger@elsewhere.example") == "opt_out"
    assert crm.rebuilds()


def test_an_erasure_never_weakens_a_hard_bounce():
    crm = Crm()
    crm.suppress(BUYER, "hard_bounce")
    assert record_erasure(crm)["reason"] == "hard_bounce"
    assert len(open_tasks(crm)) == 1


def test_the_same_erasure_recorded_twice_for_one_message_is_one_task():
    crm = Crm()
    first = record_erasure(crm, message_id="M-7")
    second = record_erasure(crm, message_id="M-7", command_id="retry-with-new-id")
    assert first["taskId"] == second["taskId"]
    assert len(crm.state.erasure_tasks) == 1


def test_two_erasures_without_a_message_are_two_tasks():
    crm = Crm()
    record_erasure(crm)
    record_erasure(crm)
    assert len(crm.state.erasure_tasks) == 2


def close(crm, task_id, outcome="Erased from the CRM and the mail archive."):
    return crm.run("close_erasure_task", {"taskId": task_id, "outcome": outcome})


def test_closing_an_erasure_task_keeps_the_block_and_the_task():
    crm = Crm()
    task_id = record_erasure(crm)["taskId"]
    close(crm, task_id)
    assert open_tasks(crm) == []
    assert crm.state.erasure_tasks[task_id].outcome.startswith("Erased")
    assert blocked(crm, BUYER) == "opt_out"
    with pytest.raises(CommandRejected, match="already closed"):
        close(crm, task_id)
    with pytest.raises(CommandRejected, match="erasure"):
        crm.release(BUYER)
    assert crm.rebuilds()


@pytest.mark.parametrize(
    ("task_id", "outcome", "message"),
    [("E-000000000000", "Done.", "no erasure task"), (None, " ", "outcome must not be blank")],
)
def test_closing_needs_a_known_task_and_an_outcome(task_id, outcome, message):
    crm = Crm()
    real = record_erasure(crm)["taskId"]
    with pytest.raises(CommandRejected, match=message):
        close(crm, task_id or real, outcome)
