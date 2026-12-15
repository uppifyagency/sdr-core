"""Run ledger and `sdr usage`: what a run spent, without what it said."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_delivery_cycle import ready, setup, start

from sdr_core.adapters.runtime import FakeRuntime, RunResult, Usage
from sdr_core.cli import main
from sdr_core.delivery import demo
from sdr_core.lanes.cycle import run_once
from sdr_core.lanes.queue import Lane, Snapshot
from sdr_core.lanes.usage import LEDGER, RunRecord, RunStatus, append, read_usage

PROFILE = Path(__file__).resolve().parents[1] / "profiles" / "corvino-labs"
NOW = datetime(2026, 12, 8, 10, tzinfo=UTC)
BASE = {
    "id": "a",
    "lane": "outreach",
    "startedAt": "2026-12-11T09:00:00+01:00",
    "finishedAt": "2026-12-11T08:01:02Z",
    "status": "completed",
    "usage": {"input": 100, "cached": 75, "output": 0},
}


def ledger(directory, *rows):
    lines = [row if isinstance(row, str) else json.dumps(row) for row in rows]
    (directory / LEDGER).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return directory


def rows(directory):
    return [json.loads(line) for line in (directory / LEDGER).read_text().splitlines()]


def clock(*moments):
    ticks = iter(moments)
    last = [moments[-1]]

    def now():
        last[0] = next(ticks, last[0])
        return last[0]

    return now


def test_run_appends_start_and_final_rows_without_prompt_or_answer(tmp_path):
    (tmp_path / "active").touch()
    runtime = FakeRuntime(
        RunResult(0, "private answer", "private log", Usage(120, 100, 7), "model-b", "low")
    )
    runtime.model = "alias"
    queue = Snapshot(new_contacts=("p1",), sendable_now=1)
    later = NOW + timedelta(seconds=90)
    assert run_once(tmp_path, PROFILE, lambda: queue, runtime, clock(NOW, later)).lane
    start, final = rows(tmp_path)
    assert start == {
        "id": start["id"],
        "lane": "outreach",
        "startedAt": NOW.isoformat(),
        "status": "running",
        "finishedAt": None,
        "failure": None,
        "requestedModel": "alias",
        "effectiveModel": None,
        "effectiveEffort": None,
        "usage": None,
    }
    assert final == start | {
        "status": "completed",
        "finishedAt": later.isoformat(),
        "effectiveModel": "model-b",
        "effectiveEffort": "low",
        "usage": {"input": 120, "cached": 100, "output": 7},
    }
    text = (tmp_path / LEDGER).read_text()
    assert "private" not in text and "Scheduled lane" not in text
    report = read_usage(tmp_path)
    assert report["anomalies"] == []
    (run,) = report["runs"]
    assert (run["seconds"], run["netInput"], run["status"]) == (90.0, 20, "completed")


@pytest.mark.parametrize(
    ("result", "status", "failure"),
    [
        (RunResult(127, stderr="Cannot launch claude: missing"), "failed", "configuration"),
        (RunResult(124, stderr="Runtime timed out"), "failed", "timeout"),
        (RunResult(0, "BLOCKED: unavailable"), "blocked", None),
    ],
)
def test_unsuccessful_run_keeps_attempted_lane_and_is_never_completed(
    tmp_path, result, status, failure
):
    (tmp_path / "active").touch()
    run_once(tmp_path, PROFILE, lambda: Snapshot(need_prospects=True), FakeRuntime(result))
    report = read_usage(tmp_path)
    (run,) = report["runs"]
    assert (run["lane"], run["status"], run["failure"]) == ("research", status, failure)
    assert report["lanes"]["research"]["statuses"] == {status: 1}
    assert report["total"]["missing"]["input"] == 1 and report["total"]["input"] is None


def test_crash_inside_the_run_is_recorded_before_it_propagates(tmp_path):
    (tmp_path / "active").touch()

    def crash(lane, workdir):
        raise RuntimeError("private detail")

    with pytest.raises(RuntimeError):
        run_once(tmp_path, PROFILE, lambda: Snapshot(report_due=True), FakeRuntime(), perform=crash)
    assert "private" not in (tmp_path / LEDGER).read_text()
    (run,) = read_usage(tmp_path)["runs"]
    assert (run["lane"], run["status"], run["failure"]) == ("replies", "failed", "other")
    assert run["finishedAt"]


def test_run_cut_short_stays_running_with_its_lane(tmp_path):
    append(tmp_path, RunRecord("lost", Lane.REPLIES, NOW, RunStatus.RUNNING))
    report = read_usage(tmp_path)
    (run,) = report["runs"]
    assert (run["status"], run["lane"], run["finishedAt"]) == ("running", "replies", None)
    assert report["total"]["statuses"] == {"running": 1} and report["anomalies"] == []


def test_no_run_no_row(tmp_path):
    run_once(tmp_path, PROFILE, Snapshot, FakeRuntime())
    (tmp_path / "active").touch()
    assert run_once(tmp_path, PROFILE, Snapshot, FakeRuntime()).status == "idle"
    assert not (tmp_path / LEDGER).exists()
    assert read_usage(tmp_path)["total"] == {
        "runs": 0,
        "withUsage": 0,
        "statuses": {},
        "input": None,
        "cached": None,
        "output": None,
        "netInput": None,
        "seconds": None,
        "missing": {"input": 0, "cached": 0, "output": 0, "netInput": 0},
    }


def test_delivery_run_without_a_model_call_spent_zero_not_unknown(tmp_path):
    ready(tmp_path)
    service, _ = setup(tmp_path)
    runtime = demo.offline()
    assert service.cycle(runtime).status == "completed" and not runtime.calls
    total = read_usage(tmp_path)["total"]
    assert (total["input"], total["output"], total["missing"]["input"]) == (0, 0, 0)


def test_delivery_run_reports_what_the_draft_call_spent(tmp_path):
    start(tmp_path)
    service, _ = setup(tmp_path)
    runtime = demo.offline()
    runtime.result = RunResult(0, runtime.result.stdout, usage=Usage(50, 10, 5), model="model-b")
    assert service.cycle(runtime).status == "completed" and len(runtime.calls) == 1
    (run,) = read_usage(tmp_path)["runs"]
    assert (run["netInput"], run["output"], run["effectiveModel"]) == (40, 5, "model-b")


def test_interval_is_half_open_and_needs_an_offset(tmp_path):
    directory = ledger(
        tmp_path, BASE, dict(BASE, id="c", startedAt="2026-12-11T09:01:00+01:00", finishedAt=None)
    )
    start = datetime.fromisoformat("2026-12-11T08:00:00+00:00")
    end = start + timedelta(minutes=1)
    report = read_usage(directory, start, end)
    assert [run["id"] for run in report["runs"]] == ["a"]
    assert (report["from"], report["to"]) == (start.isoformat(), end.isoformat())
    assert [run["id"] for run in read_usage(directory, end)["runs"]] == ["c"]
    with pytest.raises(ValueError):
        read_usage(directory, start, start)
    with pytest.raises(ValueError):
        read_usage(directory, start.replace(tzinfo=None))


def test_identical_copies_count_once_and_start_row_is_not_a_conflict(tmp_path):
    started = dict(BASE, status="running", finishedAt=None, usage=None)
    report = read_usage(ledger(tmp_path, started, BASE, BASE, started))
    assert report["anomalies"] == []
    assert report["total"]["runs"] == 1 and report["total"]["netInput"] == 25


def test_different_copies_conflict_and_the_concluded_fuller_one_wins(tmp_path):
    partial = dict(BASE, usage={"input": 100, "cached": None, "output": None})
    other_lane = dict(BASE, status="running", finishedAt=None, usage=None, lane="research")
    for copies in ((partial, BASE), (BASE, partial), (other_lane, BASE), (BASE, other_lane)):
        report = read_usage(ledger(tmp_path, *copies))
        assert report["anomalies"] == [{"type": "conflict", "id": "a", "lines": [1, 2]}]
        (run,) = report["runs"]
        assert (run["lane"], run["status"], run["netInput"]) == ("outreach", "completed", 25)


def test_missing_counters_stay_null_and_are_counted_as_missing(tmp_path):
    directory = ledger(
        tmp_path,
        dict(BASE, usage=None, status="failed", failure="usage_limit"),
        dict(BASE, id="b", usage={"input": 80}, lane=None),
        dict(BASE, id="c", usage={"input": 10, "cached": 0, "output": 3}, lane="voicemail"),
    )
    report = read_usage(directory)
    total = report["total"]
    assert (total["runs"], total["withUsage"]) == (3, 1)
    assert (total["input"], total["cached"], total["output"], total["netInput"]) == (90, 0, 3, 10)
    assert total["missing"] == {"input": 1, "cached": 2, "output": 2, "netInput": 2}
    assert set(report["lanes"]) == {"(unknown)", "outreach"}
    assert report["lanes"]["(unknown)"]["runs"] == 2
    assert report["lanes"]["outreach"]["input"] is None
    assert report["runs"][0]["failure"] == "usage_limit"
    assert {"type": "invalidField", "id": "c", "field": "lane"} in report["anomalies"]


def test_bad_values_are_anomalies_and_content_never_leaves(tmp_path):
    directory = ledger(
        tmp_path,
        dict(BASE, prompt="private prompt", stderrTail=["private"], requestedModel="alias"),
        dict(BASE, id="b", usage={"input": 0, "cached": 1, "output": True}),
        dict(BASE, id="c", effectiveModel="private text with spaces", usage="private"),
        dict(BASE, id="d", startedAt="2026-12-11T09:00:00", finishedAt="private"),
        dict(BASE, id="e", finishedAt="2026-12-11T07:00:00Z", status="private"),
        dict(BASE, id="private id"),
        "{private",
        "[]",
    )
    report = read_usage(directory)
    assert "private" not in json.dumps(report)
    kinds = [(a["type"], a.get("id") or a.get("line")) for a in report["anomalies"]]
    assert sorted(kinds, key=str) == sorted(
        [
            ("invalidTokens", "b"),
            ("cachedOverInput", "b"),
            ("invalidField", "c"),
            ("invalidTokens", "c"),
            ("invalidStart", "d"),
            ("invalidField", "e"),
            ("invalidField", "e"),
            ("missingId", 6),
            ("unreadable", 7),
            ("unreadable", 8),
        ],
        key=str,
    )
    by_id = {run["id"]: run for run in report["runs"]}
    assert set(by_id) == {"a", "b", "c", "e"}
    assert set(by_id["a"]) == {
        "id",
        "lane",
        "startedAt",
        "finishedAt",
        "status",
        "failure",
        "requestedModel",
        "effectiveModel",
        "effectiveEffort",
        "seconds",
        "input",
        "cached",
        "output",
        "netInput",
    }
    assert by_id["a"]["requestedModel"] == "alias"
    assert (by_id["b"]["input"], by_id["b"]["cached"], by_id["b"]["netInput"]) == (0, None, None)
    assert by_id["e"]["seconds"] is None and by_id["e"]["status"] is None
    assert report["total"]["statuses"] == {"completed": 3, "(unknown)": 1}


def test_cli_reads_one_state_directory(tmp_path, capsys):
    ledger(tmp_path, BASE)
    args = ["usage", "--state-dir", str(tmp_path)]
    assert main([*args, "--from", "2026-12-11T08:00:00Z", "--to", "2026-12-11T08:01:00Z"]) == 0
    assert json.loads(capsys.readouterr().out)["lanes"]["outreach"]["netInput"] == 25
    assert main([*args, "--from", "2026-12-11T08:00:00Z", "--to", "2026-12-11T08:00:00Z"]) == 2
    assert "--to must be later" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main([*args, "--from", "2026-12-11T08:00:00"])
    assert "UTC offset" in capsys.readouterr().err
    assert main(["usage", "--state-dir", str(tmp_path / "empty")]) == 0
    assert json.loads(capsys.readouterr().out)["runs"] == []
    assert not (tmp_path / "empty").exists()
