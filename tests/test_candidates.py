"""Screening of source candidates and the all-or-nothing verdict file."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from drive import Crm

from sdr_core.core.candidates import (
    Candidate,
    Decision,
    Screen,
    ScreenPolicy,
    VerdictsRejected,
    normalize,
    parse_verdicts,
    screen,
    site_host,
)
from sdr_core.core.model import ContactStatus, CrmState, EmailAddress, SourceKey

AT = datetime(2026, 12, 14, 10, tzinfo=UTC)
POLICY = ScreenPolicy(
    countries=frozenset({"IT"}),
    excluded_companies=("Golden Fork",),
    shared_domains=frozenset({"webmail.example"}),
    restricted_mail_domains=frozenset({"certified.example"}),
)


def candidate(number, **changes):
    values = {
        "key": SourceKey(f"k{number}"),
        "name": f"Trattoria {number}",
        "website": f"https://trattoria{number}.example",
        "city": "Bologna",
        "country": "IT",
        "emails": (f"info@trattoria{number}.example",),
        "contact_status": ContactStatus.FOUND,
    }
    return Candidate(**(values | changes))


def known():
    """A CRM with one prospect from a source and one suppressed address."""
    crm = Crm()
    crm.run(
        "add_prospect",
        {
            "name": "Caffè Ámbra",
            "contacts": [{"email": "owner@ambra.example"}],
            "website": "www.ambra.example",
            "city": "Parma",
            "sourceKey": "k90",
        },
    )
    crm.suppress("stop@quiet.example", "opt_out")
    return crm.state


def only(item, crm=None, policy=POLICY):
    return screen([item], crm or known(), policy)[item.key]


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, Screen.TO_JUDGE),
        ({"key": SourceKey("k90")}, Screen.DUPLICATE),
        ({"emails": ("Owner@Ambra.example",)}, Screen.DUPLICATE),
        ({"emails": ("stop+news@quiet.example",)}, Screen.DUPLICATE),
        ({"emails": ("owner+promo@ambra.example",)}, Screen.DUPLICATE),
        ({"name": "CAFFE AMBRA", "city": " parma "}, Screen.DUPLICATE),
        ({"name": "The Golden-Fork Bistro"}, Screen.EXCLUDED),
        ({"website": "https://goldenfork.example"}, Screen.EXCLUDED),
        ({"emails": ("golden.fork@webmail.example",)}, Screen.EXCLUDED),
        ({"name": "GoldenFork"}, Screen.EXCLUDED),
        # Whole words only: letters that merely contain the entry are another company.
        ({"name": "Goldenforks Deli"}, Screen.TO_JUDGE),
        ({"emails": ("mango@ldenfork.example",)}, Screen.TO_JUDGE),
        ({"name": "Caffe Ambra", "city": "Modena"}, Screen.VERIFY_IDENTITY),
        ({"website": "https://shop.ambra.example"}, Screen.VERIFY_IDENTITY),
        ({"website": "https://quiet.example", "emails": ()}, Screen.VERIFY_IDENTITY),
        ({"emails": ("sales@ambra.example",)}, Screen.VERIFY_IDENTITY),
        ({"emails": ("other@quiet.example",)}, Screen.VERIFY_IDENTITY),
        ({"website": None}, Screen.VERIFY_DATA),
        ({"website": "https://user@trattoria1.example"}, Screen.VERIFY_DATA),
        ({"website": "http://trattoria1." + "internal"}, Screen.VERIFY_DATA),  # private name
        ({"name": " "}, Screen.VERIFY_DATA),
        ({"city": None}, Screen.VERIFY_DATA),
        ({"country": "FR"}, Screen.VERIFY_DATA),
        ({"country": "Italy"}, Screen.VERIFY_DATA),
        ({"contact_status": ContactStatus.NO_EMAIL, "emails": ()}, Screen.VERIFY_CONTACT),
        ({"contact_status": ContactStatus.ERROR}, Screen.VERIFY_CONTACT),
        ({"emails": ()}, Screen.VERIFY_CONTACT),
        ({"emails": ("info@trattoria1.example", "not an address")}, Screen.VERIFY_CONTACT),
        ({"emails": ("desk@mail.certified.example",)}, Screen.VERIFY_CONTACT),
    ],
)
def test_first_matching_reason(changes, expected):
    assert only(candidate(1, **changes)) is expected


def test_lowercase_country_code_matches_the_request():
    assert only(candidate(1, country=" it ")) is Screen.TO_JUDGE


def test_earlier_reason_wins_over_later_ones():
    excluded_and_incomplete = candidate(1, name="Golden Fork", city=None, emails=())
    assert only(excluded_and_incomplete) is Screen.EXCLUDED
    duplicate_and_excluded = candidate(1, name="Golden Fork", emails=("owner@ambra.example",))
    assert only(duplicate_and_excluded) is Screen.DUPLICATE


def test_shared_mail_domain_is_not_an_identity():
    crm = Crm()
    crm.run("add_prospect", {"name": "Bar", "contacts": [{"email": "bar@webmail.example"}]})
    webmail = candidate(1, emails=("trattoria1@webmail.example",))
    assert only(webmail, crm.state) is Screen.TO_JUDGE
    assert only(webmail, crm.state, replace(POLICY, shared_domains=frozenset())) is (
        Screen.VERIFY_IDENTITY
    )


def test_candidates_sharing_name_domain_or_address_form_a_chain():
    lot = [
        candidate(1),
        candidate(2, name="Trattoria 1"),
        candidate(3, website="https://www.trattoria4.example"),
        candidate(4),
        candidate(5, emails=("info@trattoria6.example",)),
        candidate(6),
        candidate(7),
        # Screened out for its data, so it cannot pull candidate 7 into a chain.
        candidate(8, name="Trattoria 7", city=None),
    ]
    result = screen(lot, CrmState(), POLICY)
    assert [result[c.key] for c in lot] == [Screen.CHAIN] * 6 + [
        Screen.TO_JUDGE,
        Screen.VERIFY_DATA,
    ]


def test_a_shared_address_on_a_webmail_domain_is_still_a_chain():
    lot = [
        candidate(1, emails=("osteria@webmail.example",)),
        candidate(2, emails=("Osteria@Webmail.example",)),
        candidate(3, emails=("other@webmail.example",)),
    ]
    result = screen(lot, CrmState(), POLICY)
    assert list(result.values()) == [Screen.CHAIN, Screen.CHAIN, Screen.TO_JUDGE]


def test_a_repeated_key_in_one_lot_is_refused():
    with pytest.raises(ValueError, match="twice"):
        screen([candidate(1), candidate(1, name="Other")], CrmState(), POLICY)


def test_screening_does_not_change_the_crm():
    crm = known()
    before = replace(crm)
    screen([candidate(1), candidate(2)], crm, POLICY)
    assert crm == before


def test_normalize_and_site_host():
    assert normalize("  Caffè-Ámbra & Co. ") == "caffeambraco"
    assert site_host("HTTPS://WWW.Ambra.example/menu") == "ambra.example"
    for bad in (None, "", "ambra.example", "ftp://ambra.example", "https://ambra.example:8443"):
        assert site_host(bad) is None


LOT = (candidate(1), candidate(2), candidate(3, city=None))
REQUIRED = {SourceKey("k1"), SourceKey("k2")}
ADMIT = {
    "decision": "admit",
    "email": "INFO@trattoria1.example",
    "source": "https://www.trattoria1.example/contact",
    "evidence": "Opened a second room in November",
}


def test_complete_verdicts_are_typed():
    verdicts = parse_verdicts({"k1": ADMIT, "k2": {"decision": "discard"}}, LOT, REQUIRED)
    assert verdicts["k1"].decision is Decision.ADMIT
    assert verdicts["k1"].email == EmailAddress("info@trattoria1.example")
    assert verdicts["k2"].decision is Decision.DISCARD
    assert parse_verdicts({}, LOT, set()) == {}


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (None, "JSON object"),
        ([ADMIT], "JSON object"),
        ({"k1": ADMIT}, "no verdict for candidate k2"),
        ({"k1": ADMIT, "k2": {}}, "decision"),
        ({"k1": ADMIT, "k2": {"decision": "maybe"}}, "decision"),
        ({"k1": ADMIT, "k2": {"decision": "verify"}, "k9": ADMIT}, "unknown candidate"),
        ({"k1": ADMIT | {"email": "boss@trattoria1.example"}, "k2": ADMIT}, "email"),
        ({"k1": ADMIT | {"email": None}, "k2": ADMIT}, "email"),
        ({"k1": ADMIT | {"source": "https://directory.example/t1"}, "k2": ADMIT}, "source"),
        ({"k1": ADMIT | {"source": None}, "k2": ADMIT}, "source"),
        # A page of a parent host could be a directory or a hosting platform.
        ({"k1": ADMIT | {"source": "https://example/trattoria1"}, "k2": ADMIT}, "source"),
        (
            {"k1": ADMIT | {"source": "https://trattoria1.example/a\nk9 forged"}, "k2": ADMIT},
            "source",
        ),
        ({"k1": ADMIT | {"evidence": "  "}, "k2": ADMIT}, "evidence"),
        ({"k1": ADMIT | {"extra": 1}, "k2": ADMIT}, "unknown key"),
    ],
)
def test_partial_or_invalid_verdicts_are_rejected_whole(data, reason):
    with pytest.raises(VerdictsRejected, match=reason):
        parse_verdicts(data, LOT, REQUIRED)


def test_admission_rules_apply_only_to_survivors():
    # k3 was screened out: a stray verdict on it is ignored, never admitted.
    stray = ADMIT | {"email": "x@elsewhere.example"}
    verdicts = parse_verdicts(
        {"k1": ADMIT, "k2": {"decision": "verify"}, "k3": stray}, LOT, REQUIRED
    )
    assert verdicts["k2"].decision is Decision.VERIFY
