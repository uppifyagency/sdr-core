import dataclasses
import shutil
from datetime import date, datetime
from pathlib import Path

import pytest
from test_sequence import Flow, local

from sdr_core.core.codec import DecodeError, encode
from sdr_core.core.commands import Command, CommandRejected, apply, rebuild
from sdr_core.core.model import CrmState, SendingPolicy
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.send_policy import (
    SendRejected,
    check_mailbox_fresh,
    daily_cap,
    step_reservations,
)
from sdr_core.profile import load_profile

EXAMPLE = Path(__file__).resolve().parent.parent / "profiles/corvino-labs"
POLICY = SendingPolicy.from_profile(load_profile(EXAMPLE))


def command(command_id, type, payload, at):
    return Command.parse({"commandId": command_id, "type": type, "at": at, "payload": payload})


def run(*commands):
    crm, ledger = CrmState(), {}
    for revision, cmd in enumerate(commands, start=1):
        applied = apply(crm, ledger, cmd, revision)
        crm, ledger = applied.crm, applied.ledger
    return crm, ledger


def test_example_profile_becomes_a_policy():
    assert POLICY.timezone == "Europe/Rome"
    assert POLICY.workdays == (0, 1, 2, 3, 4)
    assert (POLICY.window_start, POLICY.window_end) == ("09:00", "19:00")
    assert POLICY.step_days == (0, 4, 11)
    assert POLICY.daily_ramp == (15, 25, 35, 40)
    assert (POLICY.burst_limit, POLICY.burst_window_minutes) == (4, 10)
    assert POLICY.mailbox_freshness_minutes == 60
    assert not POLICY.calendar().is_workday(datetime(2026, 12, 24).date())


def test_configure_sending_stores_the_policy_and_survives_rebuild():
    crm, ledger = run(command("c1", "configure_sending", encode(POLICY), "2026-12-14T08:00:00Z"))
    assert crm.policy == POLICY
    assert ledger["c1"].result == {"configured": True}
    assert rebuild(ledger.values()) == crm


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"timezone": "Mars/Base"}, "unknown timezone"),
        ({"workdays": [0, 0]}, "unique"),
        ({"workdays": [7]}, "0 \\(Monday\\) to 6"),
        ({"nationalHolidays": ["XX"]}, "unknown national holiday"),
        ({"closures": ["02-29"]}, "closure must be"),
        ({"windowStart": "9:00"}, "HH:MM"),
        ({"windowEnd": "08:00"}, "after window_start"),
        ({"stepDays": [1, 4]}, "start with 0"),
        ({"stepDays": [0, 4, 4]}, "strictly increasing"),
        ({"dailyRamp": [15, 0]}, "positive"),
        ({"burstLimit": 0}, "burst_limit must be at least 1"),
    ],
)
def test_invalid_policy_is_rejected_by_the_payload_decoder(change, message):
    cmd = command("c1", "configure_sending", encode(POLICY) | change, "2026-12-14T08:00:00Z")
    with pytest.raises(DecodeError, match=message):
        run(cmd)


def test_mailbox_sync_keeps_the_latest_and_rejects_the_future():
    crm, _ = run(
        command("c1", "configure_sending", encode(POLICY), "2026-12-14T08:00:00Z"),
        command(
            "c2",
            "record_mailbox_sync",
            {"syncedAt": "2026-12-14T09:00:00Z"},
            "2026-12-14T09:00:00Z",
        ),
        command(
            "c3",
            "record_mailbox_sync",
            {"syncedAt": "2026-12-14T08:30:00Z"},
            "2026-12-14T09:05:00Z",
        ),
    )
    assert crm.mailbox_synced_at == datetime.fromisoformat("2026-12-14T09:00:00+00:00")
    future = command(
        "c4", "record_mailbox_sync", {"syncedAt": "2026-12-14T10:00:00Z"}, "2026-12-14T09:10:00Z"
    )
    with pytest.raises(CommandRejected, match="after the command time"):
        apply(crm, {}, future, 4)


def test_an_open_scan_clears_freshness_until_a_later_sync_is_recorded():
    start = [
        command("c1", "configure_sending", encode(POLICY), "2026-12-14T08:00:00Z"),
        command(
            "c2",
            "record_mailbox_sync",
            {"syncedAt": "2026-12-14T09:00:00Z"},
            "2026-12-14T09:00:00Z",
        ),
        command("c3", "begin_mailbox_sync", {}, "2026-12-14T09:10:00Z"),
    ]
    crm, _ = run(*start)
    assert crm.mailbox_synced_at is None
    with pytest.raises(SendRejected, match="last sync: never"):
        check_mailbox_fresh(crm, POLICY, datetime.fromisoformat("2026-12-14T09:11:00+00:00"))
    done = command(
        "c4", "record_mailbox_sync", {"syncedAt": "2026-12-14T09:10:00Z"}, "2026-12-14T09:12:00Z"
    )
    crm, _ = run(*start, done)
    assert crm.mailbox_synced_at == datetime.fromisoformat("2026-12-14T09:10:00+00:00")


def test_stale_or_missing_mailbox_sync_blocks_sending():
    at = datetime.fromisoformat("2026-12-14T10:00:00+00:00")
    with pytest.raises(
        SendRejected, match=r"not synced in the last 60 minutes \(last sync: never\)"
    ):
        check_mailbox_fresh(CrmState(), POLICY, at)
    synced = datetime.fromisoformat("2026-12-14T08:59:00+00:00")
    stale = dataclasses.replace(CrmState(), mailbox_synced_at=synced)
    with pytest.raises(SendRejected, match="2026-12-14T08:59:00"):
        check_mailbox_fresh(stale, POLICY, at)
    fresh = dataclasses.replace(
        stale, mailbox_synced_at=datetime.fromisoformat("2026-12-14T09:00:00+00:00")
    )
    check_mailbox_fresh(fresh, POLICY, at)


def start(flow, index, when, domain=None):
    """Prepare step 1 to a new prospect and return its outreach id."""
    to = f"buyer{index}@{domain or f'acme{index}.example'}"
    prospect = flow.prospect(to)
    flow.prepare(f"O-{index}", prospect, to, 1, when)
    return f"O-{index}"


def test_fifth_reserve_in_ten_minutes_names_the_exact_unlock_instant():
    flow = Flow()
    flow.sync("2027-02-01 09:55")
    for minute in range(4):
        flow.reserve(start(flow, minute, "2027-02-01 09:50"), f"2027-02-01 10:0{minute}")
    fifth = start(flow, 4, "2027-02-01 09:50")
    with pytest.raises(SendRejected) as rejected:
        flow.reserve(fifth, "2027-02-01 10:04")
    assert rejected.value.retry_at == local("2027-02-01 10:10")
    assert "from 2027-02-01T10:10:00+01:00 (10:10 Europe/Rome)" in str(rejected.value)
    assert "4 steps reserved within 10 minutes" in str(rejected.value)
    flow.sync("2027-02-01 10:10")
    flow.reserve(fifth, "2027-02-01 10:10")


@pytest.mark.parametrize(
    ("when", "reason", "retry"),
    [
        (
            "2027-02-06 10:00",
            "2027-02-06 is not a workday (Saturday) in Europe/Rome: steps go out on workdays "
            "09:00-19:00",
            "2027-02-08 09:00",
        ),
        ("2027-02-08 08:59", "outside the send window 09:00-19:00 Europe/Rome", "2027-02-08 09:00"),
        ("2027-02-08 19:00", "outside the send window 09:00-19:00 Europe/Rome", "2027-02-09 09:00"),
    ],
    ids=["saturday", "monday-08:59", "monday-19:00"],
)
def test_reserve_outside_workday_hours_names_the_reason(when, reason, retry):
    flow = Flow()
    outreach = start(flow, 1, "2027-02-01 09:00")
    flow.sync(when)
    with pytest.raises(SendRejected) as rejected:
        flow.reserve(outreach, when)
    assert str(rejected.value) == reason
    assert rejected.value.retry_at == local(retry)


def test_ramp_reaches_25_in_week_two_and_restarts_at_15_after_five_idle_workdays():
    flow = Flow(dataclasses.replace(POLICY, burst_limit=1000, per_domain_daily=1000))
    flow.sync("2027-02-01 09:00")
    flow.reserve(start(flow, 0, "2027-02-01 09:00"), "2027-02-01 09:00")
    assert daily_cap(flow.crm, POLICY, date(2027, 2, 8)) == 25
    flow.sync("2027-02-08 09:00")
    for index in range(1, 26):
        flow.reserve(start(flow, index, "2027-02-08 09:00"), "2027-02-08 09:30")
    with pytest.raises(SendRejected, match=r"daily cap reached \(25/25, week 2 of the ramp\)"):
        flow.reserve(start(flow, 26, "2027-02-08 09:00"), "2027-02-08 09:30")
    assert daily_cap(flow.crm, POLICY, date(2027, 2, 16)) == 15
    flow.sync("2027-02-16 09:00")
    for index in range(27, 42):
        flow.reserve(start(flow, index, "2027-02-16 09:00"), "2027-02-16 09:30")
    with pytest.raises(SendRejected, match=r"daily cap reached \(15/15, week 1 of the ramp\)"):
        flow.reserve(start(flow, 42, "2027-02-16 09:00"), "2027-02-16 09:30")


def test_repeated_reserve_holds_one_cap_slot():
    flow = Flow(dataclasses.replace(POLICY, daily_ramp=(2,)))
    flow.sync("2027-02-01 10:00")
    outreach = start(flow, 1, "2027-02-01 09:00")
    first = flow.reserve(outreach, "2027-02-01 10:00", command_id="r1")
    revision = flow.revision
    assert flow.reserve(outreach, "2027-02-01 10:00", command_id="r1") == first
    assert flow.ledger["r1"].revision == revision
    before = flow.crm
    assert flow.reserve(outreach, "2027-02-01 10:01", command_id="r2") == first
    assert flow.crm == before
    assert len(step_reservations(flow.crm, date(2027, 2, 1))) == 1
    flow.reserve(start(flow, 2, "2027-02-01 09:00"), "2027-02-01 10:02")
    with pytest.raises(SendRejected, match=r"\(2/2"):
        flow.reserve(start(flow, 3, "2027-02-01 09:00"), "2027-02-01 10:03")


def test_failed_attempt_frees_its_cap_slot():
    flow = Flow(dataclasses.replace(POLICY, daily_ramp=(1,)))
    flow.sync("2027-02-01 10:00")
    flow.reserve(start(flow, 1, "2027-02-01 09:00"), "2027-02-01 10:00")
    second = start(flow, 2, "2027-02-01 09:00")
    with pytest.raises(SendRejected, match=r"\(1/1"):
        flow.reserve(second, "2027-02-01 10:01")
    flow.outcome("O-1", "failed", "2027-02-01 10:02")
    assert step_reservations(flow.crm, date(2027, 2, 1)) == []
    flow.reserve(second, "2027-02-01 10:03")


def test_per_domain_cap_spares_shared_domains():
    flow = Flow(dataclasses.replace(POLICY, shared_domains=("webmail.example",)))
    flow.sync("2027-02-01 10:00")
    for index in range(2):
        flow.reserve(start(flow, index, "2027-02-01 09:00", "acme.example"), "2027-02-01 10:00")
    with pytest.raises(SendRejected, match=r"already 2 steps today to domain acme\.example") as no:
        flow.reserve(start(flow, 2, "2027-02-01 09:00", "acme.example"), "2027-02-01 10:00")
    assert no.value.retry_at == local("2027-02-02 09:00")
    flow.sync("2027-02-01 11:00")
    for index in range(3, 6):
        flow.reserve(start(flow, index, "2027-02-01 09:00", "webmail.example"), "2027-02-01 11:00")


def test_burst_after_friday_close_reports_expiry_and_next_open_window():
    flow = Flow()
    flow.sync("2027-06-11 18:50")
    for minute in range(4):
        flow.reserve(start(flow, minute, "2027-06-11 18:50"), f"2027-06-11 18:5{minute + 1}:36")
    fifth = start(flow, 4, "2027-06-11 18:50")
    with pytest.raises(SendRejected) as rejected:
        flow.reserve(fifth, "2027-06-11 18:59:59")
    assert "2027-06-11T19:01:36+02:00" in str(rejected.value)
    assert rejected.value.retry_at == local("2027-06-14 09:00")
    flow.sync("2027-06-14 09:00")
    flow.reserve(fifth, "2027-06-14 09:00")


def test_policy_preserves_subminute_profile_window():
    profile = load_profile(EXAMPLE)
    window = profile.calendar.window
    precise = dataclasses.replace(window, start=window.start.replace(second=30))
    calendar = dataclasses.replace(profile.calendar, window=precise)
    policy = SendingPolicy.from_profile(dataclasses.replace(profile, calendar=calendar))
    assert policy.calendar().window == precise
    assert not policy.calendar().in_send_window(local("2027-02-01 09:00:29"))


def test_bound_policy_keeps_subminute_window_in_ledger(tmp_path):
    directory = shutil.copytree(EXAMPLE, tmp_path / "profile")
    path = directory / "profile.toml"
    path.write_text(
        path.read_text(encoding="utf-8").replace("start = 09:00:00", "start = 09:00:30"),
        encoding="utf-8",
    )
    rules = OperationsProfile.load(directory)
    crm, ledger = run(
        command("bind", "configure_operations", encode(rules), "2027-02-01T08:00:00Z")
    )
    assert not crm.policy.calendar().in_send_window(local("2027-02-01 09:00:29"))
    assert crm.policy.calendar().in_send_window(local("2027-02-01 09:00:30"))
    path.unlink()
    assert rebuild(ledger.values()) == crm


def test_sending_only_command_cannot_loosen_bound_caps():
    flow = Flow()
    before = flow.crm
    with pytest.raises(CommandRejected, match="cannot override"):
        flow.run(
            "configure_sending",
            encode(dataclasses.replace(POLICY, daily_ramp=(500,))),
            "2027-02-01 09:00",
        )
    assert flow.crm == before == rebuild(flow.ledger.values())


def test_sending_only_configuration_cannot_prepare_an_eligible_prospect():
    flow = Flow()
    start(flow, 1, "2027-02-01 09:00")
    _, *events = [entry.command for entry in flow.ledger.values()]
    legacy = command("legacy", "configure_sending", encode(POLICY), "2027-01-04T08:00:00Z")
    with pytest.raises(CommandRejected, match="operations profile required"):
        run(legacy, *events)
