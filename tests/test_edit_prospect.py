from dataclasses import replace

import pytest
from drive import Crm

from sdr_core.core.commands import Command, CommandRejected, apply, rebuild
from sdr_core.core.model import CrmState, EmailAddress, Stage
from sdr_core.core.suppression import is_suppressed


def command(number, email, prospect_id=None):
    payload = {"name": f" Firm {number} ", "contacts": [{"email": email}]}
    if prospect_id:
        payload["prospectId"] = prospect_id
    return Command.parse(
        {
            "type": "edit_prospect" if prospect_id else "add_prospect",
            "commandId": f"cmd-{number}",
            "at": f"2026-01-0{number}T00:00:00Z",
            "payload": payload,
        }
    )


def test_edit_preserves_identity_and_history():
    first = apply(CrmState(), {}, command(1, "old@a.example"), 1)
    key = first.result["prospectId"]
    edit = command(2, "new@a.example", key)
    updated = apply(first.crm, first.ledger, edit, 2)
    prospect = updated.crm.prospects[key]
    assert prospect.created_at == first.crm.prospects[key].created_at
    assert prospect.name == "Firm 2"
    assert prospect.contacts[0].email == "new@a.example"
    assert rebuild(updated.ledger.values()) == updated.crm
    assert apply(updated.crm, updated.ledger, edit, 3).replayed
    with pytest.raises(CommandRejected, match="already belongs"):
        apply(updated.crm, updated.ledger, command(3, "old@a.example"), 3)


def test_edit_does_not_reset_stage_or_take_another_contact():
    first = apply(CrmState(), {}, command(1, "one@a.example"), 1)
    key = first.result["prospectId"]
    second = apply(first.crm, first.ledger, command(2, "two@b.example"), 2)
    with pytest.raises(CommandRejected, match="already belongs"):
        apply(second.crm, second.ledger, command(3, "TWO@b.example", key), 3)
    with pytest.raises(CommandRejected, match="unknown prospect"):
        apply(second.crm, second.ledger, command(3, "new@a.example", "unknown"), 3)
    contacted = replace(first.crm.prospects[key], stage=Stage.CONTACTED)
    crm = CrmState(prospects={key: contacted})
    updated = apply(crm, first.ledger, command(3, "one@a.example", key), 3)
    assert updated.crm.prospects[key].stage == Stage.CONTACTED


def test_edit_cannot_reintroduce_a_suppressed_contact_or_tag():
    crm = Crm()
    email = "owner@studio.example"
    key = crm.prospect(email)
    crm.ingest("stop", "Unsubscribe", sender=email)
    payload = {"name": "Corrected", "prospectId": key, "contacts": [{"email": email.upper()}]}
    crm.run("edit_prospect", payload, command_id="rename")
    crm.run("edit_prospect", payload, command_id="rename")
    assert crm.state.prospects[key].name == "Corrected"
    assert len(crm.ledger) == 3
    assert is_suppressed(crm.state, EmailAddress(email)) == "opt_out"
    revised = [{"email": "desk@studio.example"}]
    crm.run("edit_prospect", payload | {"contacts": revised})
    for blocked in (email, "OWNER+desk@studio.example"):
        with pytest.raises(CommandRejected, match="suppressed"):
            crm.run("edit_prospect", payload | {"contacts": [*revised, {"email": blocked}]})
    assert len(crm.ledger) == 4
    assert crm.rebuilds()
