import dataclasses
from datetime import datetime
from pathlib import Path

import pytest

from sdr_core.core.codec import DecodeError, encode
from sdr_core.core.commands import Command, CommandRejected, apply, rebuild
from sdr_core.core.model import CrmState, SendingPolicy
from sdr_core.core.send_policy import SendRejected, check_mailbox_fresh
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
