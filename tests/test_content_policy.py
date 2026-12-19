import tomllib
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sdr_core.core.content_policy import check_characters, check_content, render_body
from sdr_core.core.model import (
    CommandRejected,
    Contact,
    EmailAddress,
    MessageId,
    Outreach,
    OutreachId,
    Prospect,
    ProspectId,
    Reply,
    SequenceStep,
)
from sdr_core.profile import ProfileError, load_profile, parse_profile

FILE = Path(__file__).resolve().parents[1] / "profiles/corvino-labs/profile.toml"
PROFILE = load_profile(FILE)
NOW = datetime(2026, 2, 10, 10, tzinfo=UTC)
TO = EmailAddress("team@room.example")
PROSPECT = Prospect(ProspectId("room"), "Room", (Contact(TO),), NOW, country="IT")
REPLY = Reply(MessageId("question"))
FIRST = SequenceStep(1)


def draft(text, purpose=FIRST, subject="The new room", profile=PROFILE, prospect=PROSPECT):
    return Outreach(
        OutreachId("draft"),
        prospect.id,
        TO,
        subject,
        render_body(profile, prospect, text),
        purpose,
        "hash",
        NOW,
    )


@pytest.mark.parametrize("country", ["US", "usa", " U.S. ", "United States"])
def test_authoritative_signature_and_footer(country):
    p = replace(PROSPECT, country=country)
    mail = draft("Hello", prospect=p)
    signature = f"{PROFILE.agent.name}\n{PROFILE.agent.title}\n{PROFILE.company.name}"
    assert mail.body == f"Hello\n\n{signature}\n\n{PROFILE.legal_footer['US']}"
    assert render_body(PROFILE, p, mail.body) == mail.body
    assert render_body(PROFILE, PROSPECT, "Hello") == f"Hello\n\n{signature}"
    check_content(PROFILE, p, mail, ())
    for damaged in ("Hello", mail.body.removesuffix(PROFILE.legal_footer["US"]), mail.body + "!"):
        with pytest.raises(CommandRejected, match="signature or legal footer"):
            check_content(PROFILE, p, replace(mail, body=damaged), ())
    with pytest.raises(CommandRejected, match="postal address"):
        render_body(replace(PROFILE, legal_footer={"US": "Opt out here"}), p, "Hello")


@pytest.mark.parametrize(
    "price", ["2,999.99 EUR", "€2.999,99", "2 999 euro", "EUR 2999", "2\xa0999€"]
)
def test_floor_also_applies_to_replies(price):
    with pytest.raises(CommandRejected, match="below"):
        check_content(PROFILE, PROSPECT, draft(price, REPLY), ())


def test_price_requires_explicit_permission():
    text = "The work starts at 3,000 EUR."
    check_content(PROFILE, PROSPECT, draft(text, REPLY), ())
    with pytest.raises(CommandRejected, match="price not allowed"):
        check_content(PROFILE, PROSPECT, draft(text), ())
    yes = replace(PROFILE, pricing=replace(PROFILE.pricing, allow_first_step=True))
    check_content(yes, PROSPECT, draft(text), ())
    with pytest.raises(CommandRejected, match="below"):
        check_content(yes, PROSPECT, draft("Hi", subject="Only €900"), ())
    with pytest.raises(CommandRejected, match="profile currency"):
        check_content(yes, PROSPECT, draft("From $500"), ())
    check_content(PROFILE, PROSPECT, draft("Design for 10 European cities"), ())


@pytest.mark.parametrize("body", ["Virtual-Assistant", "10 secondi gratis", "Free\ntrial"])
def test_profile_phrases(body):
    with pytest.raises(CommandRejected, match="forbidden"):
        check_content(PROFILE, PROSPECT, draft(body, REPLY), ())


def test_booking_depends_on_actual_copy_and_purpose():
    url = PROFILE.call.url
    for copy in ("Book here please", "Grazie, prenoti qui"):
        check_content(PROFILE, PROSPECT, draft(f"{copy} {url}", REPLY), ())
        with pytest.raises(CommandRejected, match="call link"):
            check_content(PROFILE, PROSPECT, draft(f"{copy} {url}"), ())
    for copy in ("Bonjour merci voici", "Hallo hier buchen", ""):
        with pytest.raises(CommandRejected, match="supported language"):
            check_content(PROFILE, PROSPECT, draft(f"{copy} {url}", REPLY), ())


def test_subject_links_and_copy_similarity_exclude_the_signature():
    for subject in ("room", "NEW ROOM", "A room!"):
        with pytest.raises(CommandRejected, match="subject"):
            check_content(PROFILE, PROSPECT, draft("Hi", subject=subject), ())
    with pytest.raises(CommandRejected, match="links"):
        check_content(PROFILE, PROSPECT, draft("https://a.example https://b.example"), ())
    mail = draft("Hello Sam I like the vaulted ceiling in your room")
    previous = replace(
        draft("Hello Max I like the vaulted ceiling in your room"),
        id=OutreachId("other"),
        prospect_id=ProspectId("P-HALL"),
        to=EmailAddress("max@hall.example"),
    )
    with pytest.raises(CommandRejected, match="similar"):
        check_content(PROFILE, PROSPECT, mail, (previous,))
    check_content(PROFILE, PROSPECT, mail, (replace(previous, to=TO),))
    check_content(PROFILE, PROSPECT, draft("What about the floor?"), (previous,))


@pytest.mark.parametrize(
    "section,key,value",
    [
        ("pricing", "allow_first_step", 1),
        ("content", "similarity_percent", 101),
        ("labels", "segment", {"fact": "test"}),
        ("labels", "opening", {"fact": ""}),
    ],
)
def test_bad_policy_rejected(section, key, value):
    data = tomllib.loads(FILE.read_text(encoding="utf-8"))
    data[section][key] = value
    with pytest.raises(ProfileError, match=rf"{section}\.{key}"):
        parse_profile(data)


def test_old_profiles_default_to_no_price_and_no_experiments():
    data = tomllib.loads(FILE.read_text(encoding="utf-8"))
    del data["pricing"]["allow_first_step"], data["content"], data["labels"]
    profile = parse_profile(data)
    assert not profile.pricing.allow_first_step
    assert not profile.labels


@pytest.mark.parametrize(
    "text",
    [
        "Una sala in citt?, con soffitti alti.",
        "Le scrivo perch? non trovo il piano.",
        "La sala ? pronta da maggio.",
        "Il caff\ufffd vicino alla piazza.",
        "Das Geb?ude ist laut.",
    ],
)
def test_copy_with_lost_accents_is_refused(text):
    with pytest.raises(CommandRejected, match="accents are lost"):
        check_characters(text)


@pytest.mark.parametrize(
    "text",
    [
        "Is the room loud? We can measure it.",
        "\u00bfEs ruidosa la sala? S\u00ed o no.",
        "Who decides?\nthe owner, I suppose.",
        "See https://room.example/plan?floor=two and room.example/?a=b for the plan.",
        "Really?!",
    ],
)
def test_ordinary_questions_and_links_pass(text):
    check_characters(text)
