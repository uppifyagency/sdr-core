from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from samples import AT, research

from sdr_core.core.codec import decode, encode
from sdr_core.core.commands import Command, apply
from sdr_core.core.deals import Deal, DealStage
from sdr_core.core.model import CommandRejected, CrmState, MessageId
from sdr_core.core.operations_profile import OperationsProfile

RULES = OperationsProfile.load(Path("profiles/corvino-labs"))
DAY = RULES.profile.calendar.local_date(AT)


def run(crm, kind, **payload):
    command = Command.parse(dict(commandId="event", type=kind, at=AT.isoformat(), payload=payload))
    result = apply(crm, {}, command, 1)
    assert result.crm == decode(CrmState, encode(result.crm))
    replay = apply(result.crm, result.ledger, command, 2)
    assert replay.replayed and replay.result == result.result and replay.crm == result.crm
    return result.crm


@pytest.fixture
def crm():
    state = CrmState(operations=RULES)
    for name in ("alpha", "beta"):
        state = run(
            state,
            "add_prospect",
            name=name,
            contacts=[dict(email=f"{name}@cafe.test")],
            segment="restaurants",
            country="IT",
        )
    return state


def test_parking_is_atomic_local_and_can_be_reversed(crm):
    a, b = crm.prospects
    first = dict(prospectId=a, reason="Renovating")
    second = dict(prospectId=b, reason="On leave", until=(DAY + timedelta(days=365)).isoformat())
    parked = run(crm, "park_batch", parks=[first, second])
    assert parked.parked[a].until == DAY + timedelta(days=30)
    assert parked.parked[b].until == DAY + timedelta(days=365)
    resumed = run(parked, "park", **first, until=DAY.isoformat())
    assert resumed.parked[a].until == DAY
    for parks in (
        [],
        [first, first],
        [first, second | {"reason": " "}],
        [first, second | {"until": (DAY + timedelta(days=366)).isoformat()}],
        [first] * 2001,
    ):
        with pytest.raises(CommandRejected):
            run(crm, "park_batch", parks=parks)
        assert not crm.parked


@pytest.mark.parametrize(
    ("transition", "stage"),
    [
        ("handoff", "discovery"),
        ("book_call", "call_booked"),
        ("offer_sent", "offer"),
        ("nurture", "nurture"),
        ("won", "won"),
        ("lost", "lost"),
    ],
)
def test_transition_commands_store_only_legal_deals(crm, transition, stage):
    pid = next(iter(crm.prospects))
    deal = Deal.inbound(MessageId("in"), AT, RULES.profile.calendar)
    state = replace(crm, deals={pid: deal})
    changed = run(
        state,
        "update_deal",
        prospectId=pid,
        transition=transition,
        action="Call",
        reason="supplier",
        evidence="Written response",
    )
    assert changed.deals[pid].stage == DealStage(stage)
    if stage in ("lost", "won"):
        with pytest.raises(ValueError, match="closed"):
            run(changed, "update_deal", prospectId=pid, transition="book_call")


def test_bound_admission_and_experiment_allocations(crm):
    a, b = crm.prospects
    with pytest.raises(CommandRejected, match="axis"):
        run(crm, "record_dossier", prospectId=a, research=encode(research()), choices={})
    with pytest.raises(CommandRejected, match="unknown market"):
        run(
            crm,
            "record_prospecting",
            market="unknown",
            region="north",
            day=DAY.isoformat(),
            prospectIds=[],
            evidence="No matches",
        )
    choices = dict(
        rooms="seen", need="uncovered", timing="now", budget="hint", access="decision_maker"
    )
    payload = dict(research=encode(research()), choices=choices)
    crm = run(crm, "record_dossier", prospectId=a, **payload)
    crm = run(
        crm,
        "declare_experiment",
        id="open",
        dimension="opening",
        eligible=["forged"],
        variants=[dict(label=k, rule=v) for k, v in RULES.profile.labels["opening"].items()],
    )
    assert set(crm.experiments[0].assignments) == {a}
    crm = run(crm, "record_dossier", prospectId=b, **payload)
    assert {v.label for v in crm.experiments[0].assignments.values()} == {"fact", "question"}


def test_receipt_replay_and_second_daily_report_refusal(crm):
    state = run(crm, "record_report", receipt="provider-1")
    assert state.report_days == (DAY,)
    with pytest.raises(CommandRejected, match="already recorded"):
        run(state, "record_report", receipt="provider-2")
