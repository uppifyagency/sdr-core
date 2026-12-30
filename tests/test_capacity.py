"""Offline scheduler tests with a fixed clock and a real run ledger."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from test_lane_cycle import NOW, PROFILE

from sdr_core.adapters.runtime import FakeRuntime, RunResult, Usage
from sdr_core.lanes.capacity import Band, estimate
from sdr_core.lanes.cycle import run_once
from sdr_core.lanes.queue import Lane, PendingReply, ReplyState, Snapshot
from sdr_core.lanes.usage import LEDGER, RunRecord, RunStatus, append

RESET = NOW - timedelta(hours=1)
END = NOW + timedelta(hours=2)
RESEARCH = Snapshot(need_prospects=True)
CONTACTS = Snapshot(new_contacts=("new",), sendable_now=1)
FOLLOW = replace(CONTACTS, follow_ups=("due",))
REPLY = replace(FOLLOW, replies=(PendingReply("a", ReplyState.AGENT),))


def configure(root, **changes):
    data = {
        "observedReset": RESET.isoformat(),
        "until": END.isoformat(),
        "budget": 100,
        "weights": {"input": 1, "cached": 0, "output": 2},
    }
    (root / "capacity.json").write_text(json.dumps(data | changes))
    (root / "active").touch()


def record(spent=10):
    return RunRecord(
        "one",
        Lane.RESEARCH,
        RESET,
        RunStatus.COMPLETED,
        NOW,
        usage=Usage(spent + 5, 9, 2),
    )


def tick(root, queue, now=NOW, runtime=None):
    return run_once(root, PROFILE, lambda: queue, runtime or FakeRuntime(), lambda: now)


@pytest.mark.parametrize(
    ("remaining", "band"),
    [
        (50, "normal"),
        (49, "reduced"),
        (30, "reduced"),
        (29, "priority"),
        (15, "priority"),
        (14, "replies"),
        (-10, "replies"),
    ],
)
def test_bands(tmp_path, remaining, band):
    configure(tmp_path)
    run = record(100 - remaining)
    append(tmp_path, replace(run, status=RunStatus.RUNNING, finished_at=None, usage=None))
    append(tmp_path, run)
    append(tmp_path, run)
    assert estimate(tmp_path, NOW) == band
    for queue, allowed in [
        (RESEARCH, remaining >= 30),
        (CONTACTS, remaining >= 30),
        (FOLLOW, remaining >= 15),
        (REPLY, True),
    ]:
        runtime = FakeRuntime(RunResult(0, usage=Usage(0, 0, 0)))
        result = tick(tmp_path, queue, runtime=runtime)
        assert result.band == band
        assert result.status == ("completed" if allowed else "reserved")
        assert bool(runtime.calls) == allowed
        if queue == REPLY:
            assert result.lane == Lane.REPLIES
        if band == "priority" and queue == FOLLOW:
            assert "Only due followUps" in runtime.calls[0][0]
    later = tick(tmp_path, RESEARCH, NOW + timedelta(minutes=10))
    assert (later.lane == Lane.RESEARCH) == (remaining >= 50)


def test_weights_thresholds_and_no_send_slot(tmp_path):
    configure(
        tmp_path,
        weights={"input": 1, "cached": 2, "output": 2},
        thresholds={"normal": 90, "reduced": 73, "priority": 60},
    )
    append(tmp_path, record())
    assert estimate(tmp_path, NOW) == Band.PRIORITY  # 72 left
    assert tick(tmp_path, replace(FOLLOW, sendable_now=0)).status == "idle"
    assert tick(tmp_path, replace(CONTACTS, reminders=("due",))).lane == Lane.REPLIES


@pytest.mark.parametrize(
    "changes",
    [
        {"until": NOW.isoformat()},
        {"observedReset": END.isoformat()},
        {"observedReset": "2026-12-08T09:00"},
        {"budget": True},
        {"budget": 0},
        {"weights": {"input": 0, "cached": 0, "output": 0}},
        {"weights": {"input": -1, "cached": 1, "output": 1}},
        {"weights": {"input": 1}},
        {"thresholds": {"normal": 30}},
    ],
)
def test_invalid_or_expired_window(tmp_path, changes):
    configure(tmp_path, **changes)
    append(tmp_path, record())
    assert estimate(tmp_path, NOW) == Band.UNKNOWN


@pytest.mark.parametrize(
    "change",
    [
        {"usage": None},
        {"usage": Usage(10, None, 1)},
        {"usage": Usage(2, 3, 0)},
        {"usage": Usage(10, 0, -1)},
        {"finished_at": None},
        {"finished_at": NOW + timedelta(seconds=1)},
        {"started_at": RESET - timedelta(seconds=1)},
        {
            "started_at": RESET - timedelta(seconds=1),
            "status": RunStatus.RUNNING,
            "finished_at": None,
        },
    ],
)
def test_incomplete_or_crossing_reset(tmp_path, change):
    configure(tmp_path)
    append(tmp_path, replace(record(), **change))
    assert tick(tmp_path, RESEARCH).status == "reserved"
    assert tick(tmp_path, REPLY).lane == Lane.REPLIES


def test_missing_torn_and_conflicting_data(tmp_path):
    configure(tmp_path)
    assert estimate(tmp_path, NOW) == Band.UNKNOWN
    (tmp_path / LEDGER).touch()
    assert estimate(tmp_path, NOW) == Band.UNKNOWN
    append(tmp_path, record())
    append(tmp_path, record(30))
    assert estimate(tmp_path, NOW) == Band.UNKNOWN
    (tmp_path / LEDGER).write_text('{"id":"a","id":"b"}')
    assert estimate(tmp_path, NOW) == Band.UNKNOWN
    (tmp_path / LEDGER).write_text('{"id":')
    assert estimate(tmp_path, NOW) == Band.UNKNOWN
    (tmp_path / "capacity.json").unlink()
    assert tick(tmp_path, RESEARCH).lane == Lane.RESEARCH


def test_pause_survives_removal_and_old_window_stays_invalid(tmp_path):
    configure(tmp_path)
    append(tmp_path, record())
    failed = FakeRuntime(RunResult(1, stderr="429 quota", usage=Usage(1, 0, 0)))
    resume = tick(tmp_path, REPLY, runtime=failed).resume_at
    assert resume == NOW + timedelta(hours=1)
    (tmp_path / "capacity.json").unlink()
    assert tick(tmp_path, REPLY).status == "paused"
    configure(tmp_path)
    assert (
        tick(tmp_path, REPLY, resume, FakeRuntime(RunResult(0, usage=Usage(0, 0, 0)))).band
        == Band.UNKNOWN
    )
    assert tick(tmp_path, RESEARCH, resume).status == "reserved"
    configure(tmp_path, observedReset=resume.isoformat())
    assert tick(tmp_path, RESEARCH, resume).band == Band.NORMAL


def test_completed_exactly_at_reset_is_outside(tmp_path):
    configure(tmp_path)
    append(
        tmp_path,
        replace(record(), started_at=RESET - timedelta(hours=1), finished_at=RESET, usage=None),
    )
    assert estimate(tmp_path, RESET) == Band.NORMAL


def test_priority_never_falls_back_to_first_contact_on_reread(tmp_path, monkeypatch):
    from test_delivery_cycle import ready, setup

    from sdr_core.delivery import demo

    ready(tmp_path)
    host, box = setup(tmp_path)
    configure(tmp_path, until=(demo.NOW + timedelta(hours=1)).isoformat())
    append(tmp_path, record(80))
    original = host._lane_queue
    reads = []

    def queue(snap, now):
        actual = original(snap, now)
        reads.append(actual)
        return replace(actual, follow_ups=("disappears",)) if len(reads) == 1 else actual

    monkeypatch.setattr(host, "_lane_queue", queue)
    runtime = demo.offline()
    outcome = host.cycle(runtime)
    assert len(reads) == 2 and reads[-1].new_contacts
    assert outcome.status == "blocked" and outcome.band == Band.PRIORITY
    assert not box.sent and not runtime.calls


def test_stall_cannot_bypass_reserve(tmp_path):
    configure(tmp_path)
    append(tmp_path, record(80))
    runtime = FakeRuntime(RunResult(0, usage=Usage(0, 0, 0)))
    for i in range(4):
        queue = replace(FOLLOW, new_contacts=(str(i),), need_prospects=True)
        outcome = tick(tmp_path, queue, runtime=runtime)
    assert outcome.status == "stalled"
    assert len(runtime.calls) == 3


def test_review_backlog_respects_research_band_and_provider_pause(tmp_path):
    from sdr_core.lanes.queue import summarize

    data = {
        "replies": [],
        "deals": {"reminders": []},
        "uncertain": [],
        "reportDue": False,
        "sendableNow": 0,
        "followUps": [],
        "newContacts": [],
        "toResearch": [],
        "prospectingDue": [],
        "needProspects": False,
        "reviewCount": 61,
        "toReview": [],
    }
    configure(tmp_path)
    append(tmp_path, record(60))
    assert tick(tmp_path, summarize(data)).status == "idle"
    data["toReview"] = [{"prospectId": "due"}]
    queue = summarize(data)
    assert tick(tmp_path, queue, NOW + timedelta(minutes=10)).status == "reserved"
    failed = FakeRuntime(RunResult(1, stderr="429 quota"))
    start = NOW + timedelta(minutes=20)
    assert tick(tmp_path, queue, start, failed).lane == Lane.RESEARCH
    ledger = (tmp_path / LEDGER).read_bytes()
    assert tick(tmp_path, queue, start).status == "paused"
    assert "warning" not in json.loads((tmp_path / "heartbeat.json").read_text())
    assert tick(tmp_path, replace(queue, replies=REPLY.replies), start).status == "paused"
    assert json.loads((tmp_path / "heartbeat.json").read_text())["warning"] == "work_pending"
    assert (tmp_path / LEDGER).read_bytes() == ledger


def spend(root, remaining):
    configure(root)
    run = record(100 - remaining)
    append(root, replace(run, status=RunStatus.RUNNING, finished_at=None, usage=None))
    append(root, run)
    append(root, run)


def test_a_send_waiting_for_proof_is_not_work(tmp_path):
    spend(tmp_path, 14)
    runtime = FakeRuntime(RunResult(0, usage=Usage(0, 0, 0)))
    waiting = replace(RESEARCH, uncertain=("waiting",))
    for minutes in range(4):
        outcome = tick(tmp_path, waiting, NOW + timedelta(minutes=minutes), runtime)
        assert outcome.status == "reserved" and outcome.band == Band.REPLIES
    assert not runtime.calls


def test_a_reply_that_makes_no_progress_still_stalls_beside_a_waiting_send(tmp_path):
    spend(tmp_path, 14)
    runtime = FakeRuntime(RunResult(0, usage=Usage(0, 0, 0)))
    stuck = replace(RESEARCH, replies=REPLY.replies, uncertain=("waiting",))
    statuses = [tick(tmp_path, stuck, runtime=runtime).status for _ in range(4)]
    assert statuses == ["completed", "completed", "completed", "stalled"]
    assert len(runtime.calls) == 3


def test_a_send_waiting_for_proof_does_not_hold_first_contacts(tmp_path):
    spend(tmp_path, 50)
    outcome = tick(tmp_path, replace(CONTACTS, uncertain=("waiting",)))
    assert outcome.status == "completed" and outcome.lane == Lane.OUTREACH
