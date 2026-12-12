import pytest

from sdr_core.core.codec import DecodeError
from sdr_core.core.commands import (
    Command,
    CommandIdReused,
    CommandRejected,
    apply,
    rebuild,
)
from sdr_core.core.model import CrmState


def add(command_id, email, name="Acme", at="2026-12-12T10:00:00+00:00"):
    return Command.parse(
        {
            "commandId": command_id,
            "type": "add_prospect",
            "at": at,
            "payload": {"name": name, "contacts": [{"email": email}]},
        }
    )


def run(*commands):
    crm, ledger = CrmState(), {}
    for revision, command in enumerate(commands, start=1):
        applied = apply(crm, ledger, command, revision)
        crm, ledger = applied.crm, applied.ledger
    return crm, ledger


def test_add_prospect_creates_a_prospect_to_contact():
    crm, ledger = run(add("c1", "Buyer@acme.example"))
    (prospect,) = crm.prospects.values()
    assert prospect.contacts[0].email == "buyer@acme.example"
    assert ledger["c1"].result == {"prospectId": prospect.id, "stage": "to_contact"}


def test_same_id_and_content_is_replayed_without_change():
    crm, ledger = run(add("c1", "a@acme.example"))
    again = apply(crm, ledger, add("c1", "a@acme.example"), 2)
    assert again.replayed
    assert again.crm == crm
    assert again.ledger == ledger
    assert again.result == ledger["c1"].result


def test_same_content_at_a_different_time_is_still_a_replay():
    crm, ledger = run(add("c1", "a@acme.example"))
    again = apply(crm, ledger, add("c1", "a@acme.example", at="2026-12-13T09:00:00+01:00"), 2)
    assert again.replayed
    assert again.crm == crm


def test_same_id_with_different_content_is_rejected_and_changes_nothing():
    crm, ledger = run(add("c1", "a@acme.example"))
    before = (crm, dict(ledger))
    with pytest.raises(CommandIdReused):
        apply(crm, ledger, add("c1", "b@acme.example"), 2)
    assert (crm, dict(ledger)) == before


def test_rebuild_from_the_ledger_matches_the_state():
    crm, ledger = run(
        add("c1", "a@acme.example", name="Acme"),
        add("c2", "b@beta.example", name="Beta"),
        add("c3", "c@gamma.example", name="Gamma"),
    )
    assert len(crm.prospects) == 3
    assert rebuild(ledger.values()) == crm


def test_contact_already_on_another_prospect_is_rejected():
    crm, ledger = run(add("c1", "a@acme.example"))
    with pytest.raises(CommandRejected, match="already belongs"):
        apply(crm, ledger, add("c2", "A@acme.example", name="Other"), 2)


def test_unknown_command_type_is_rejected():
    with pytest.raises(CommandRejected, match="unknown command type"):
        Command.parse(
            {"commandId": "c1", "type": "drop_table", "at": "2026-12-12T10:00:00Z", "payload": {}}
        )


def test_invalid_payload_names_its_path():
    command = Command.parse(
        {
            "commandId": "c1",
            "type": "add_prospect",
            "at": "2026-12-12T10:00:00Z",
            "payload": {"name": "Acme", "contacts": [{"email": "nope"}]},
        }
    )
    with pytest.raises(DecodeError, match=r"\$\.payload\.contacts\[0\]\.email"):
        apply(CrmState(), {}, command, 1)
