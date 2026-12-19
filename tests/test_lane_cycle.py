import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sdr_core.adapters.runtime import FailureClass, FakeRuntime, RunResult
from sdr_core.cli import main
from sdr_core.lanes.cycle import run_once
from sdr_core.lanes.queue import Lane, Snapshot

PROFILE = Path(__file__).resolve().parents[1] / "profiles" / "corvino-labs"
NOW = datetime(2026, 12, 8, 10, tzinfo=UTC)


def switch(path, action="activate"):
    assert main([action, "--state-dir", str(path)]) == 0


def test_gate_precedes_queue_profile_and_runtime(tmp_path):
    runtime = FakeRuntime()
    # Only inactive installations skip the read. A usage pause checks local work.
    for action in (None, "suspend"):
        if action:
            switch(tmp_path)
            switch(tmp_path, action)
        outcome = run_once(tmp_path, tmp_path, lambda: pytest.fail("read queue"), runtime)
        assert outcome.status == "suspended"
    assert runtime.calls == []


@pytest.mark.parametrize(
    ("message", "reset"),
    [
        # Captured terminal failure, Claude Code 2.1.346, December 12.
        (
            "You've hit your 5-hour limit · resets 1:20pm (Europe/Rome)",
            NOW.replace(hour=12, minute=20),
        ),
        # Codex: upstream scheduler test_regia.py, billing links omitted.
        (
            "ERROR: You\u2019ve hit your usage limit. … try again at Dec 8th, 2026 9:15 PM.",
            NOW.replace(hour=21, minute=15),
        ),
        ("429 quota", NOW + timedelta(hours=1)),
    ],
)
def test_quota_survives_restart_until_exact_reset(tmp_path, message, reset):
    switch(tmp_path)
    failed = FakeRuntime(RunResult(1, stderr=message))
    first = run_once(tmp_path, PROFILE, lambda: Snapshot(report_due=True), failed, lambda: NOW)
    assert first.failure == FailureClass.USAGE_LIMIT
    assert first.resume_at == reset
    switch(tmp_path, "activate")
    fresh = FakeRuntime()

    def attempt(at):
        return run_once(tmp_path, PROFILE, lambda: Snapshot(report_due=True), fresh, lambda: at)

    assert attempt(reset - timedelta(seconds=1)).status == "paused"
    assert not fresh.calls
    assert attempt(reset).status == "completed"
    assert len(fresh.calls) == 1


@pytest.mark.parametrize("damaged", [b"", b"{", b"\xff", b'{"history": 1}'])
def test_damaged_state_does_not_stop_the_runs(tmp_path, damaged):
    switch(tmp_path)
    (tmp_path / "cycle.json").write_bytes(damaged)
    runtime = FakeRuntime(RunResult(1, stderr="429 quota"))

    def attempt():
        return run_once(tmp_path, PROFILE, lambda: Snapshot(report_due=True), runtime, lambda: NOW)

    assert attempt().failure == FailureClass.USAGE_LIMIT
    assert attempt().status == "paused"  # a limit that still holds is recorded again


def test_auth_requires_reactivation(tmp_path):
    switch(tmp_path)
    runtime = FakeRuntime(RunResult(1, stderr="401 Unauthorized"))
    assert (
        run_once(tmp_path, PROFILE, lambda: Snapshot(report_due=True), runtime).failure
        == FailureClass.AUTH
    )
    assert (
        run_once(tmp_path, PROFILE, lambda: pytest.fail("auth read"), runtime).status == "suspended"
    )
    switch(tmp_path)
    assert run_once(tmp_path, PROFILE, Snapshot, runtime).status == "idle"
    assert len(runtime.calls) == 1


def test_stall_is_lane_specific_and_retries_after_one_hour(tmp_path):
    switch(tmp_path)
    runtime = FakeRuntime()

    def attempt(queue, at=NOW):
        return run_once(tmp_path, PROFILE, lambda: queue, runtime, lambda: at)

    queue = Snapshot(report_due=True, need_prospects=True)
    for _ in range(3):
        assert attempt(queue).lane == Lane.REPLIES
    assert attempt(queue).lane == Lane.RESEARCH
    assert attempt(Snapshot(report_due=True)).status == "stalled"
    assert attempt(queue, NOW + timedelta(hours=1)).lane == Lane.REPLIES
    assert len(runtime.calls) == 5


@pytest.mark.parametrize(
    ("queue", "lane", "minutes", "skill"),
    [
        (Snapshot(report_due=True), "replies", 15, "handle-replies"),
        (Snapshot(new_contacts=("p1",), sendable_now=1), "contacts", 15, "first-contact"),
        (Snapshot(need_prospects=True), "research", 20, "research-account"),
    ],
)
def test_one_rendered_lane(tmp_path, queue, lane, minutes, skill):
    switch(tmp_path)
    runtime = FakeRuntime()
    assert run_once(tmp_path, PROFILE, lambda: queue, runtime).status == "completed"
    [(prompt, directory, timeout, effort)] = runtime.calls
    assert f"Scheduled lane: {lane}" in prompt
    command = "outreach" if lane == "contacts" else lane
    assert f"sdr queue --lane {command}" in prompt
    assert f"name: {skill}" in prompt
    assert "{{" not in prompt
    assert not directory.exists()
    assert timeout == timedelta(minutes=minutes)
    assert effort is None


# Instrument the actual entrypoint in both interpreters. No provider executable is needed.
CHILD = """
import sys,time
from pathlib import Path
from sdr_core.cli import main
from sdr_core.adapters.runtime import FakeRuntime, RunResult
from sdr_core.lanes import cycle
cycle.HEARTBEAT_SECONDS = 0.05
root = Path(sys.argv[3])
def record(self, *args):
    with (root / "calls").open("a") as out:
        print("called", file=out)
    end = time.monotonic() + 10
    while not (root / "release").exists() and time.monotonic() < end:
        time.sleep(0.01)
    return RunResult(0)
FakeRuntime.run = record
sys.exit(main())
"""


def wait_for(predicate):
    end = time.monotonic() + 8
    while not predicate():
        assert time.monotonic() < end
        time.sleep(0.02)


def test_two_processes_only_one_runtime(tmp_path):
    switch(tmp_path)
    (tmp_path / "queue.json").write_text('{"needProspects":true}')
    command = [
        sys.executable,
        "-c",
        CHILD,
        "run",
        "--state-dir",
        str(tmp_path),
        "--profile",
        str(PROFILE),
    ]
    env = dict(os.environ, PYTHONPATH=str(PROFILE.parents[1] / "src"))

    def heartbeat():
        return json.loads((tmp_path / "heartbeat.json").read_text())

    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True, env=env) as first:
        try:
            wait_for((tmp_path / "calls").exists)
            initial = heartbeat()
            assert initial["outcome"]["status"] == "running"
            wait_for(lambda: heartbeat()["at"] != initial["at"])
            second = subprocess.check_output(command, text=True, timeout=5, env=env)
            assert json.loads(second)["status"] == "busy"
            assert (tmp_path / "calls").read_text().splitlines() == ["called"]
        finally:
            (tmp_path / "release").touch()
        assert json.loads(first.communicate(timeout=5)[0])["status"] == "completed"
        assert first.returncode == 0
    assert heartbeat()["outcome"]["status"] == "completed"


@pytest.mark.parametrize(
    "result,status",
    [
        (RunResult(124, stderr="Runtime timed out"), "failed"),
        (RunResult(0, stdout="BLOCKED: unavailable"), "blocked"),
    ],
)
def test_unsuccessful_starts_cannot_starve_research(tmp_path, result, status):
    switch(tmp_path)
    runtime = FakeRuntime(result)
    queue = Snapshot(report_due=True, need_prospects=True)
    for _ in range(3):
        outcome = run_once(tmp_path, PROFILE, lambda: queue, runtime)
        assert outcome.lane == Lane.REPLIES
        assert outcome.status == status
    assert run_once(tmp_path, PROFILE, lambda: queue, runtime).lane == Lane.RESEARCH
