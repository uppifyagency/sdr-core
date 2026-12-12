import itertools
from datetime import UTC, datetime

import pytest
from samples import notes, research

from sdr_core.core.model import (
    TRANSITIONS,
    CommandId,
    Contact,
    CrmState,
    Dossier,
    EmailAddress,
    IllegalTransition,
    Outreach,
    OutreachId,
    OutreachStatus,
    Persona,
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


def test_notes_name_the_field_its_words_and_the_cap():
    with pytest.raises(ValueError, match=r"read: 26 words, at most 25\. Write it as you would say"):
        notes(read="word " * 26)
    with pytest.raises(ValueError, match=r"details\[1\]: 7 words, at most 6"):
        notes(details=("ok", "one two three four five six seven"))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"details": ("only one",)}, "details must list 2 to 3 items"),
        ({"details": ("a", "b", "c", "d")}, "details must list 2 to 3 items"),
        ({"for_whom": "  "}, "for_whom must not be blank"),
        ({"quote": ""}, "quote must not be blank"),
    ],
)
def test_notes_reject_wrong_shapes(changes, message):
    with pytest.raises(ValueError, match=message):
        notes(**changes)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"what_they_do": "too short"}, "what_they_do must be 40 to 1500"),
        ({"hook": "x" * 1501}, "hook must be 30 to 1500"),
        ({"material": "  photos  "}, "material must be 20 to 500"),
        ({"current_solution": "none"}, "current_solution must be 20 to 500"),
        ({"angle": " "}, "angle must be 1 to 1500"),
        ({"language": "EN"}, "language must be two lowercase letters"),
        ({"sources": ()}, "sources must list 1 to 20"),
        ({"sources": ("https://a.example",) * 21}, "sources must list 1 to 20"),
        ({"sources": ("ftp://a.example",)}, "public http"),
        ({"sources": ("https://localhost/x",)}, "public http"),
        ({"sources": ("https://a.example/has space",)}, "public http"),
    ],
)
def test_research_checks_its_invariants(changes, message):
    with pytest.raises(ValueError, match=message):
        research(**changes)


def test_persona_role_must_not_be_blank():
    with pytest.raises(ValueError, match=r"persona\.role"):
        Persona(role=" ")


def test_a_prospect_has_no_dossier_until_research_is_recorded():
    assert prospect().dossier is None
    dossier = Dossier(research(), {"need": "uncovered"}, AT)
    assert prospect(dossier=dossier).dossier == dossier
