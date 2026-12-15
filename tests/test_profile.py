import copy
import os
import subprocess
import sys
import tomllib
from datetime import date, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sdr_core.cli import main
from sdr_core.core.model import EmailAddress
from sdr_core.profile import Issue, Profile, ProfileError, load_profile, parse_profile

REPO = Path(__file__).resolve().parents[1]
EXAMPLE = REPO / "profiles/corvino-labs"


def example_data() -> dict:
    return tomllib.loads((EXAMPLE / "profile.toml").read_text(encoding="utf-8"))


def issues_of(data: dict) -> list[str]:
    with pytest.raises(ProfileError) as error:
        parse_profile(data)
    return [str(issue) for issue in error.value.issues]


def fields_of(data: dict) -> set[str]:
    with pytest.raises(ProfileError) as error:
        parse_profile(data)
    return {issue.field for issue in error.value.issues}


def test_profile_uses_normalized_crm_addresses():
    data = example_data()
    data["owner"]["email"] = "Lee@Studio.TEST"
    profile = parse_profile(data)
    assert profile.owner.email == "lee@studio.test"
    for address in (
        profile.owner.email,
        profile.report.to,
        profile.mailboxes.send,
        profile.mailboxes.owner,
        *profile.mailboxes.read_only,
    ):
        assert isinstance(address, EmailAddress)


def test_example_profile_parses_into_the_values_in_the_file():
    profile = load_profile(EXAMPLE)
    assert isinstance(profile, Profile)
    assert profile.company.name == "Corvino Labs"
    assert profile.company.domain == "corvino-labs.example"
    assert profile.company.country == "IT"
    assert profile.agent.name == "Ginevra"
    assert profile.agent.title == "Country Manager"
    assert profile.owner.name == "Marta Ferri"
    assert profile.owner.email == "marta@corvino-labs.example"
    assert profile.mailboxes.send == "ginevra@corvino-labs.example"
    cal = profile.calendar
    assert cal.tz == ZoneInfo("Europe/Rome")
    assert cal.workdays == frozenset(range(5))
    assert cal.national == ("IT",)
    assert cal.closures_yearly == {(12, 24), (12, 31)}
    assert (cal.window.start, cal.window.end) == (time(9), time(19))
    assert profile.sequence.step_days == (0, 4, 11)
    assert profile.caps.daily_ramp == (15, 25, 35, 40)
    assert profile.caps.ramp_restart_idle_workdays == 5
    assert profile.caps.per_domain_daily == 2
    assert profile.caps.mailbox_freshness == timedelta(minutes=60)
    assert (profile.burst.limit, profile.burst.window) == (4, timedelta(minutes=10))
    assert [(m.name, m.prospecting_at) for m in profile.markets] == [
        ("italy", time(11)),
        ("europe", time(13, 30)),
        ("usa", time(16)),
    ]
    assert profile.markets[2].countries == ("US",)
    assert profile.call.url == "https://meet.corvino-labs.example/marta-30min"
    assert profile.call.languages == {"it", "en"}
    assert (profile.report.at, profile.report.to) == (time(18, 30), profile.owner.email)
    assert profile.company.postal_address in profile.legal_footer["US"]
    assert (profile.pricing.currency, profile.pricing.floor) == ("EUR", Decimal(3000))


def test_example_calendar_skips_closures_and_easter_monday():
    cal = load_profile(EXAMPLE / "profile.toml").calendar
    assert cal.add_workdays(date(2027, 3, 26), 1) == date(2027, 3, 30)
    assert cal.add_workdays(date(2027, 12, 23), 1) == date(2027, 12, 27)


def test_issue_renders_field_then_message():
    assert str(Issue("send_window.start", "missing required key")) == (
        "send_window.start: missing required key"
    )


def test_missing_table_is_one_issue_naming_the_table():
    data = example_data()
    del data["send_window"]
    assert issues_of(data) == ["send_window: missing required table"]


def test_missing_key_names_the_dotted_path():
    data = example_data()
    del data["send_window"]["start"]
    assert issues_of(data) == ["send_window.start: missing required key"]


@pytest.mark.parametrize(
    ("mutate", "field"),
    [
        (lambda d: d["caps"].update(per_domian_daily=2), "caps.per_domian_daily"),
        (lambda d: d.update(extras={}), "extras"),
        (lambda d: d["calendar"].update(timezone="Europe/Bologna"), "calendar.timezone"),
        (
            lambda d: d["calendar"]["holidays"].update(national=["IT", "XX"]),
            "calendar.holidays.national[1]",
        ),
        (lambda d: d["sequence"].update(step_days=[0, 4, 4]), "sequence.step_days"),
        (lambda d: d["sequence"].update(step_days=[1, 4, 11]), "sequence.step_days"),
        (lambda d: d["markets"][1].update(countries=["Germany"]), "markets[1].countries[0]"),
        (lambda d: d["company"].update(country="it"), "company.country"),
        (lambda d: d["report"].update(at="6:30pm"), "report.at"),
        (lambda d: d["report"].update(at="24:00"), "report.at"),
        (lambda d: d["send_window"].update(start=time(20)), "send_window.end"),
        (lambda d: d["caps"].update(daily_ramp=[15, 10]), "caps.daily_ramp"),
        (lambda d: d["caps"].update(daily_ramp=[]), "caps.daily_ramp"),
        (lambda d: d["caps"].update(daily_ramp=[0, 10]), "caps.daily_ramp[0]"),
        (lambda d: d["burst"].update(limit=True), "burst.limit"),
        (lambda d: d["call"].update(url="http://meet.corvino-labs.example/x"), "call.url"),
        (lambda d: d["call"].update(languages=[]), "call.languages"),
        (lambda d: d["call"].update(languages=["ita"]), "call.languages[0]"),
        (lambda d: d["markets"][2].update(name="italy"), "markets[2].name"),
        (lambda d: d["markets"][0].pop("regions"), "markets[0].regions"),
        (lambda d: d["markets"][0].update(regions=[]), "markets[0].regions"),
        (lambda d: d["markets"][0].update(regions=[" "]), "markets[0].regions[0]"),
        (lambda d: d["markets"][0].update(regions=["A", "A "]), "markets[0].regions"),
        (lambda d: d["markets"].clear(), "markets"),
        (lambda d: d["legal_footer"].update(usa="x"), "legal_footer.usa"),
        (lambda d: d["legal_footer"].update(US=""), "legal_footer.US"),
        (lambda d: d["pricing"].update(floor=-1), "pricing.floor"),
        (lambda d: d["pricing"].update(currency="euro"), "pricing.currency"),
        (lambda d: d["owner"].update(email="marta"), "owner.email"),
        (
            lambda d: d["mailboxes"].update(read_only=["ok@corvino-labs.example", "x"]),
            "mailboxes.read_only[1]",
        ),
        (lambda d: d["calendar"].update(workdays=["mon", "funday"]), "calendar.workdays[1]"),
        (
            lambda d: d["calendar"]["holidays"].update(closures=["02-30"]),
            "calendar.holidays.closures[0]",
        ),
        (
            lambda d: d["calendar"]["holidays"].update(closures=["02-29"]),
            "calendar.holidays.closures[0]",
        ),
        (
            lambda d: d["calendar"]["holidays"].update(closures=["2027-13-01"]),
            "calendar.holidays.closures[0]",
        ),
        (lambda d: d.update(company="Corvino Labs"), "company"),
        (lambda d: d["company"].update(domain="-.-"), "company.domain"),
        (lambda d: d["calendar"].update(workdays=["mon", "mon"]), "calendar.workdays"),
        (lambda d: d["calendar"].update(timezone="Europe"), "calendar.timezone"),
        (
            lambda d: d["caps"].update(mailbox_freshness_minutes=10**19),
            "caps.mailbox_freshness_minutes",
        ),
        (lambda d: d["burst"].update(window_minutes=24 * 60 + 1), "burst.window_minutes"),
        (lambda d: d["legal_footer"].pop("US"), "markets[2].countries[0]"),
    ],
)
def test_invalid_value_names_its_field(mutate, field):
    data = example_data()
    mutate(data)
    assert field in fields_of(data)


def test_every_issue_is_reported_in_one_pass():
    data = example_data()
    del data["burst"]
    data["calendar"]["timezone"] = "Mars/Olympus"
    data["calendar"]["holidays"]["national"] = ["ZZ"]
    data["sequence"]["step_days"] = [0, 11, 4]
    data["markets"][1]["countries"] = ["DE", "france"]
    data["send_window"]["start"] = "9am"
    data["caps"]["typo"] = 1
    assert fields_of(data) == {
        "burst",
        "calendar.timezone",
        "calendar.holidays.national[0]",
        "sequence.step_days",
        "markets[1].countries[1]",
        "send_window.start",
        "caps.typo",
    }


def test_valid_alternatives_are_accepted():
    data = example_data()
    data["send_window"] = {"start": "08:30", "end": "17:00"}
    data["calendar"]["holidays"] = {"national": ["IT", "US"], "closures": ["2027-08-16"]}
    data["pricing"]["floor"] = "2999.50"
    cal = parse_profile(data).calendar
    assert cal.window.start == time(8, 30)
    assert cal.closures_once == {date(2027, 8, 16)}
    assert not cal.is_workday(date(2027, 11, 25))
    assert parse_profile(data).pricing.floor == Decimal("2999.50")


def test_input_data_is_not_modified():
    data = example_data()
    before = copy.deepcopy(data)
    parse_profile(data)
    assert data == before


def test_bad_toml_is_one_issue_on_profile_toml(tmp_path):
    (tmp_path / "profile.toml").write_text("[company\nname = 1\n")
    with pytest.raises(ProfileError) as error:
        load_profile(tmp_path)
    assert [issue.field for issue in error.value.issues] == ["profile.toml"]


def test_missing_file_is_one_issue_on_profile_toml(tmp_path):
    with pytest.raises(ProfileError) as error:
        load_profile(tmp_path)
    assert [issue.field for issue in error.value.issues] == ["profile.toml"]


def broken_copy(tmp_path: Path, edit) -> Path:
    target = tmp_path / "broken"
    target.mkdir()
    text = (EXAMPLE / "profile.toml").read_text(encoding="utf-8")
    (target / "profile.toml").write_text(edit(text), encoding="utf-8")
    return target


def without_send_window(text: str) -> str:
    head, rest = text.split("[send_window]\n", 1)
    return head + rest.split("\n\n", 1)[1]


def without_send_window_start(text: str) -> str:
    return text.replace("start = 09:00:00\n", "", 1)


def test_verify_accepts_the_example_profile(capsys):
    assert main(["verify", "--root", str(REPO), "--profile", str(EXAMPLE)]) == 0
    assert capsys.readouterr().out == "sdr verify: ok\n"


def test_verify_names_a_missing_table(tmp_path, capsys):
    bad = broken_copy(tmp_path, without_send_window)
    assert main(["verify", "--root", str(REPO), "--profile", str(bad)]) == 1
    assert f"{bad}: send_window: missing required table" in capsys.readouterr().out


def test_verify_names_a_missing_key(tmp_path, capsys):
    bad = broken_copy(tmp_path, without_send_window_start)
    assert main(["verify", "--root", str(REPO), "--profile", str(bad)]) == 1
    assert f"{bad}: send_window.start: missing required key" in capsys.readouterr().out


def test_verify_command_fails_on_a_broken_profile(tmp_path):
    bad = broken_copy(tmp_path, without_send_window)
    result = subprocess.run(
        [sys.executable, "-m", "sdr_core", "verify", "--profile", str(bad)],
        cwd=REPO,
        env={**os.environ, "PYTHONPATH": str(REPO / "src")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "send_window: missing required table" in result.stdout


def test_hostile_nesting_is_an_issue_not_a_crash(tmp_path):
    (tmp_path / "profile.toml").write_text("a = " + "[" * 5000 + "]" * 5000 + "\n")
    with pytest.raises(ProfileError) as error:
        load_profile(tmp_path)
    assert [issue.field for issue in error.value.issues] == ["profile.toml"]


@pytest.mark.parametrize("value", [False, 0, -1, 1.5, "15"])
def test_reply_target_requires_positive_integer(value):
    data = example_data()
    data["report"]["reply_target_minutes"] = value
    assert fields_of(data) == {"report.reply_target_minutes"}
