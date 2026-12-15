"""add_prospect: the segment's countries, the source key and the screening rules of a profile."""

import json
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

from sdr_core.cli import main
from sdr_core.core.codec import decode, encode
from sdr_core.core.commands import HANDLERS, Command, apply, rebuild
from sdr_core.core.model import CommandRejected, CrmState
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.prospects import prospect_id_for
from sdr_core.core.store import Store
from sdr_core.profile import ProfileError, parse_profile

EXAMPLE = Path(__file__).resolve().parents[1] / "profiles/corvino-labs"
RULES = OperationsProfile.load(EXAMPLE)
AT = "2026-12-14T15:00:00Z"


class Flow:
    def __init__(self, crm=None):
        self.crm, self.ledger = crm or CrmState(operations=RULES), {}

    def run(self, kind, **payload):
        key = f"c{len(self.ledger)}"
        command = Command.parse({"commandId": key, "type": kind, "at": AT, "payload": payload})
        applied = apply(self.crm, self.ledger, command, len(self.ledger) + 1)
        self.crm, self.ledger = applied.crm, applied.ledger
        return applied.result

    def add(self, email, **fields):
        return self.run("add_prospect", name="Cafe", contacts=[{"email": email}], **fields)


@pytest.mark.parametrize("country", ["FR", "US", "it", "Italy", "Italia", "", None])
def test_country_outside_the_segment_is_refused(country):
    flow = Flow()
    with pytest.raises(CommandRejected, match="outside the markets of segment 'restaurants'"):
        flow.add("a@cafe.example", segment="restaurants", country=country)
    assert not flow.crm.prospects


def test_segment_countries_are_iso_codes_and_unknown_segments_are_refused():
    flow = Flow()
    flow.add("a@cafe.example", segment="restaurants", country="IT")
    flow.add("b@desk.example", segment="workspaces", country="US")
    with pytest.raises(CommandRejected, match="unknown segment"):
        flow.add("c@cafe.example", segment="florists", country="IT")
    # Without a segment there is no market to check, as for a site form.
    flow.add("d@cafe.example", country="FR")
    assert len(flow.crm.prospects) == 3


def test_an_edit_cannot_move_a_prospect_outside_its_segment():
    flow = Flow()
    pid = flow.add("a@cafe.example", segment="restaurants", country="IT")["prospectId"]
    loose = flow.add("d@cafe.example", country="FR")["prospectId"]
    edit = {"name": "Cafe", "contacts": [{"email": "a@cafe.example"}]}
    for changes in ({"country": "FR"}, {"country": None}, {"segment": "florists"}):
        payload = {"segment": "restaurants", "country": "IT"} | changes
        with pytest.raises(CommandRejected, match=r"outside the markets|unknown segment"):
            flow.run("edit_prospect", prospectId=pid, **edit, **payload)
    with pytest.raises(CommandRejected, match="outside the markets"):
        other = {"name": "Cafe", "contacts": [{"email": "d@cafe.example"}]}
        flow.run("edit_prospect", prospectId=loose, **other, segment="restaurants", country="FR")
    flow.run("edit_prospect", prospectId=pid, **edit, segment="workspaces", country="US")
    assert flow.crm.prospects[pid].country == "US"


def test_an_edit_may_still_correct_a_record_that_predates_the_rule():
    old = Flow(CrmState())
    pid = old.add("a@cafe.example", segment="restaurants", country="FR")["prospectId"]
    flow = Flow(replace(old.crm, operations=RULES))
    edit = {"prospectId": pid, "contacts": [{"email": "a@cafe.example"}]}
    flow.run("edit_prospect", **edit, name="Cafe Nouveau", segment="restaurants", country="FR")
    assert flow.crm.prospects[pid].name == "Cafe Nouveau"


def test_commands_accepted_before_the_market_rule_still_rebuild(monkeypatch):
    """A ledger holds what was accepted. A rule that arrives later refuses only new commands."""
    cafe = {"name": "Cafe", "contacts": [{"email": "a@cafe.example"}]}
    outside = {"segment": "restaurants", "country": "FR"}
    block = {
        "market": "italy",
        "day": "2026-12-14",
        "region": "Emilia-Romagna",
        "prospectIds": ["P-4B4AB8C5E84A"],
        "evidence": "Source request",
        "requestId": "R-1",
        "screening": {"admitted": 1},
    }
    lot = {
        "admissions": [
            {"name": "Bar", "contacts": [{"email": "b@bar.example"}], "sourceKey": "k1"} | outside
        ],
        "block": block,
    }
    old = Flow(CrmState())
    old.run("configure_operations", **encode(RULES))
    with monkeypatch.context() as before_the_rule:
        for kind in ("add_prospect", "edit_prospect", "record_source_lot"):
            handler = replace(HANDLERS[kind], admit=None)
            before_the_rule.setitem(HANDLERS, kind, handler)
        pid = old.add("a@cafe.example", **outside)["prospectId"]
        moved = old.add("c@cafe.example", segment="restaurants", country="IT")["prospectId"]
        old.run(
            "edit_prospect",
            prospectId=moved,
            **cafe | {"contacts": [{"email": "c@cafe.example"}]},
            **outside,
        )
        lot["block"]["prospectIds"] = [prospect_id_for("b@bar.example")]
        old.run("record_source_lot", **lot)
    assert [p.country for p in old.crm.prospects.values()] == ["FR", "FR", "FR"]
    assert rebuild(old.ledger.values()) == old.crm

    now = Flow(old.crm)
    now.ledger = dict(old.ledger)
    for kind, payload in [
        ("add_prospect", {"name": "Cafe", "contacts": [{"email": "new@cafe.example"}]} | outside),
        ("edit_prospect", {"prospectId": pid} | cafe | {"segment": "restaurants", "country": "ES"}),
        ("record_source_lot", lot | {"block": block | {"requestId": "R-2"}}),
    ]:
        with pytest.raises(CommandRejected, match="outside the markets"):
            now.run(kind, **payload)
    assert now.crm == old.crm == rebuild(now.ledger.values())
    # The accepted commands themselves replay with their recorded results.
    for entry in old.ledger.values():
        replayed = apply(now.crm, now.ledger, entry.command, 99)
        assert replayed.replayed and replayed.result == entry.result and replayed.crm == old.crm


def test_market_check_needs_the_configured_rules():
    flow = Flow(CrmState())
    flow.add("a@cafe.example", segment="restaurants", country="FR")
    assert len(flow.crm.prospects) == 1


def test_source_key_is_kept_unique_and_fixed():
    flow = Flow(CrmState())
    first = flow.add("a@cafe.example", sourceKey="k1", city="Parma")["prospectId"]
    assert flow.crm.prospects[first].source_key == "k1"
    assert flow.crm.prospects[first].city == "Parma"
    with pytest.raises(CommandRejected, match="source key k1 already belongs"):
        flow.add("b@cafe.example", sourceKey="k1")
    plain = flow.add("c@cafe.example")["prospectId"]
    assert flow.crm.prospects[plain].source_key is None
    edit = {"prospectId": first, "name": "Cafe Uno", "contacts": [{"email": "a@cafe.example"}]}
    flow.run("edit_prospect", **edit)
    assert flow.crm.prospects[first].source_key == "k1"
    assert flow.crm.prospects[first].city == "Parma"
    flow.run("edit_prospect", **edit, city="Modena", sourceKey="k1")
    assert flow.crm.prospects[first].city == "Modena"
    with pytest.raises(CommandRejected, match="cannot change"):
        flow.run("edit_prospect", **edit, sourceKey="k2")
    with pytest.raises(ValueError, match="SourceKey"):
        flow.add("d@cafe.example", sourceKey="not a key")
    assert flow.crm == rebuild(flow.ledger.values()) == decode(CrmState, encode(flow.crm))


def data(**screening):
    profile = tomllib.loads((EXAMPLE / "profile.toml").read_text(encoding="utf-8"))
    return profile | {"screening": screening}


def test_profile_screening_is_optional_and_validated():
    assert RULES.profile.screening.excluded_companies == ()
    parsed = parse_profile(
        data(excluded_companies=[" Golden Fork "], restricted_mail_domains=["certified.example"])
    )
    assert parsed.screening.excluded_companies == ("Golden Fork",)
    assert parsed.screening.restricted_mail_domains == ("certified.example",)
    assert parse_profile(data()).screening == RULES.profile.screening
    for bad, field in [
        ({"excluded_companies": ["a&b"]}, "screening.excluded_companies[0]"),
        ({"excluded_companies": "Golden Fork"}, "screening.excluded_companies"),
        (
            {"restricted_mail_domains": ["Certified.Example"]},
            "screening.restricted_mail_domains[0]",
        ),
        ({"companies": []}, "screening.companies"),
    ]:
        with pytest.raises(ProfileError) as error:
            parse_profile(data(**bad))
        assert [issue.field for issue in error.value.issues] == [field]


def test_contact_check_cli_lists_and_closes(tmp_path, capsys):
    store = Store(tmp_path)
    block = {
        "market": "italy",
        "day": "2026-12-14",
        "region": "Emilia-Romagna",
        "prospectIds": [],
        "evidence": "Source request",
        "requestId": "R-1",
        "screening": {"verify_contact": 1},
        "contactChecks": [
            {
                "key": "k1",
                "name": "Trattoria",
                "website": "https://trattoria.example",
                "city": "Bologna",
                "country": "IT",
                "contactStatus": "no_email",
            }
        ],
    }
    for revision, (kind, payload) in enumerate(
        [("configure_operations", encode(RULES)), ("record_prospecting", block)]
    ):
        store.execute(
            revision,
            Command.parse({"commandId": kind, "type": kind, "at": AT} | {"payload": payload}),
        )
    common = ["--data-dir", str(tmp_path), "--profile", str(EXAMPLE)]
    assert main(["contact-checks", *common]) == 0
    (check,) = json.loads(capsys.readouterr().out)
    assert check["name"] == "Trattoria" and check["closedAt"] is None
    assert main(["queue", *common]) == 0
    assert json.loads(capsys.readouterr().out)["contactChecks"] == [check]
    for lane in ("research", "outreach", "replies"):
        assert main(["queue", "--lane", lane, *common]) == 0
        assert "contactChecks" not in json.loads(capsys.readouterr().out)
    payload = json.dumps({"checkId": check["id"], "outcome": "excluded"})
    close = ["close-contact-check", *common, "--command-id", "close-1", "--payload", payload]
    assert main(close) == 0
    capsys.readouterr()
    assert main(["contact-checks", *common]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert main(["queue", *common]) == 0
    assert json.loads(capsys.readouterr().out)["contactChecks"] == []
    assert not store.read().crm.prospects
