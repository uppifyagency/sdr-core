import json

import pytest

from sdr_core.core.model import Notes
from sdr_core.delivery.draft import Brief, proposal


def test_only_copy_crosses_model_boundary():
    notes = Notes("A restaurant", "Lunch guests", ("glass ceiling", "stone floor"))
    prompt = Brief(notes, "en", 1, False, {}).prompt()
    assert "glass ceiling" in prompt and "@" not in prompt
    value = proposal('{"type":"prepare_step","payload":{"subject":"Lunch room","body":"Hi"}}')
    assert value.payload.body == "Hi"


@pytest.mark.parametrize(
    "kind",
    [
        "configure_operations",
        "configure_sending",
        "reserve",
        "outcome",
        "record_mailbox_sync",
        "release_recipient",
        "ingest_message",
        "add_prospect",
    ],
)
def test_model_cannot_command_the_crm(kind):
    with pytest.raises(ValueError, match=r"^invalid draft proposal$"):
        proposal(json.dumps({"type": kind, "payload": {"body": "Hello"}}))


@pytest.mark.parametrize(
    "extra",
    [
        '"to":"other@buyer.test"',
        '"outreachId":"different"',
        '"step":1',
        '"body":"rewrite"',
        '"outsideExperiment":"bypass"',
        '"farewell":"\\ud800"',
    ],
)
def test_model_cannot_replace_the_target_or_duplicate_fields(extra):
    with pytest.raises(ValueError, match=r"^invalid draft proposal$"):
        proposal('{"type":"prepare_step","payload":{"body":"Hi",' + extra + "}}")
