import itertools
from datetime import UTC, datetime

import pytest

from sdr_core.core.model import (
    TRANSITIONS,
    CommandId,
    Contact,
    CrmState,
    EmailAddress,
    IllegalTransition,
    Outreach,
    OutreachId,
    OutreachStatus,
    Prospect,
    ProspectId,
    SequenceStep,
    Suppression,
    SuppressionReason,
)

AT = datetime(2026, 12, 12, tzinfo=UTC)


@pytest.mark.parametrize("value", ["", "-leading", "has space", "x" * 201, "a/b"])
def test_invalid_ids_raise(value):
    with pytest.raises(ValueError, match="invalid ProspectId"):
        ProspectId(value)


def test_command_id_is_capped_at_150_characters():
    assert CommandId("c" * 150) == "c" * 150
    with pytest.raises(ValueError):
        CommandId("c" * 151)


@pytest.mark.parametrize("value", ["", "plain", "a@b", "a b@c.example", "<a@b.example>"])
def test_invalid_emails_raise(value):
    with pytest.raises(ValueError, match="invalid email address"):
        EmailAddress(value)


def test_email_is_normalized():
    assert EmailAddress("  Buyer@ACME.Example ") == "buyer@acme.example"


def prospect(**overrides):
    fields = {
        "id": ProspectId("P-1"),
        "name": "Acme",
        "contacts": (Contact(EmailAddress("a@acme.example")),),
        "created_at": AT,
    } | overrides
    return Prospect(**fields)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"name": "  "}, "blank"),
        ({"contacts": ()}, "at least one contact"),
        (
            {
                "contacts": (
                    Contact(EmailAddress("a@acme.example")),
                    Contact(EmailAddress("A@acme.example")),
                )
            },
            "unique",
        ),
    ],
)
def test_prospect_invariants(overrides, message):
    with pytest.raises(ValueError, match=message):
        prospect(**overrides)


def outreach(status):
    return Outreach(
        id=OutreachId("O-1"),
        prospect_id=ProspectId("P-1"),
        to=EmailAddress("a@acme.example"),
        subject="Hello",
        body="Body",
        purpose=SequenceStep(1),
        content_hash="abc",
        created_at=AT,
        status=status,
    )


@pytest.mark.parametrize(("start", "end"), list(itertools.product(OutreachStatus, repeat=2)))
def test_outreach_advances_only_along_transitions(start, end):
    current = outreach(start)
    if end in TRANSITIONS[start]:
        assert current.advance(end) == outreach(end)
    else:
        with pytest.raises(IllegalTransition):
            current.advance(end)


def test_a_suppression_filed_under_another_address_is_rejected():
    block = Suppression(EmailAddress("a@acme.example"), SuppressionReason.REFUSAL, "note", AT)
    with pytest.raises(ValueError, match="suppressions key"):
        CrmState(suppressions={EmailAddress("b@acme.example"): block})
