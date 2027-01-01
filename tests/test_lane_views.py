import json
from dataclasses import replace
from datetime import datetime, timedelta
from threading import Event

import pytest
from test_delivery_cycle import ready, setup
from test_lane_cycle import NOW, PROFILE, switch
from test_queue import draft, snapshot
from test_sequence_integration import START, started

from sdr_core.adapters.runtime import FakeRuntime, RunResult
from sdr_core.cli import main
from sdr_core.core.codec import decode
from sdr_core.core.queue import build_queue
from sdr_core.delivery import demo
from sdr_core.delivery.report import ReportMode
from sdr_core.lanes import cycle
from sdr_core.lanes.queue import Lane, Snapshot, lane_queue, load_queue

COMMON = {"date", "configured", "cap", "remaining", "inWindow", "mailboxFresh", "sendableNow"}


@pytest.mark.parametrize(
    ("lane", "fields"),
    [
        (
            "replies",
            {"ownerNotes", "notesToConfirm", "replies", "deals", "reportDue", "uncertain"},
        ),
        (
            "outreach",
            {
                "followUps",
                "historicalFollowUps",
                "followUpsPaused",
                "newContacts",
                "labels",
                "nextSendAt",
            },
        ),
        (
            "research",
            {
                "toClassify",
                "toResearch",
                "toReview",
                "reviewCount",
                "prospectingDue",
                "needProspects",
                "segments",
                "deferred",
            },
        ),
    ],
)
def test_lane_cli_preserves_only_its_rows(tmp_path, monkeypatch, capsys, lane, fields):
    queue = snapshot(draft())
    for key in ("followUps", "newContacts", "toResearch", "replies"):
        queue.details[key] = [{"id": str(i), "state": "agent"} for i in reversed(range(45))]
    queue.details["toReview"] = [{"prospectId": "p1", "previousVersion": 0, "parked": True}]
    queue.details["reviewCount"] = 67
    monkeypatch.setattr("sdr_core.core.queue.build_queue", lambda *_: queue)
    args = ["queue", "--profile", str(PROFILE), "--data-dir", str(tmp_path)]
    assert main(args) == 0
    full = json.loads(capsys.readouterr().out)
    assert main([*args, "--lane", lane]) == 0
    view = json.loads(capsys.readouterr().out)
    if lane != "replies":
        assert view.pop("repliesPending") is True
    assert view == {key: full[key] for key in COMMON | fields}
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("key", ["mailboxFresh", "labels", "replies", "deals", "reminders"])
def test_missing_field_fails_command(tmp_path, monkeypatch, capsys, key):
    queue = snapshot(draft())
    del (queue.details["deals"] if key == "reminders" else queue.details)[key]
    monkeypatch.setattr("sdr_core.core.queue.build_queue", lambda *_: queue)
    args = ["queue", "--profile", str(PROFILE), "--data-dir", str(tmp_path)]
    assert main([*args, "--lane", "outreach"]) == 2
    output = capsys.readouterr()
    assert not output.out and "incomplete queue" in output.err


def test_priority_uses_only_agent_messages_and_due_reminders():
    data = snapshot(draft()).as_json()
    data["replies"] = [{"state": "owner"}, {"state": "closed"}]
    assert lane_queue(data, Lane.RESEARCH)["repliesPending"] is False
    data["deals"]["reminders"] = [{"prospectId": "p1"}]
    assert lane_queue(data, Lane.RESEARCH)["repliesPending"] is True
    data["replies"] = None
    with pytest.raises(ValueError):
        lane_queue(data, Lane.RESEARCH)


def test_only_open_sends_reach_pause_reader(tmp_path):
    assert snapshot(started()).as_json()["uncertain"] == []
    flow = draft()
    path = tmp_path / "queue.json"

    def check(ids):
        data = snapshot(flow).as_json()
        path.write_text(json.dumps(data))
        assert lane_queue(data, Lane.REPLIES)["uncertain"] == ids
        assert load_queue(path).uncertain == tuple(ids)

    check([])
    flow.reserve("draft", START)
    check(["draft"])
    flow.outcome("draft", "unknown", START)
    check(["draft"])


def pause(path, now=NOW):
    switch(path)
    failed = FakeRuntime(RunResult(1, stderr="429 quota"))
    return cycle.run_once(path, PROFILE, lambda: Snapshot(need_prospects=True), failed, lambda: now)


@pytest.mark.parametrize(
    ("data", "warning"),
    [
        ({"replies": [{"id": "private", "state": "agent"}]}, "work_pending"),
        ({"reminders": ["private"]}, "work_pending"),
        ({"uncertain": ["private"]}, "work_pending"),
        ({"replies": [{"id": "private", "state": "owner"}], "needProspects": True}, None),
        ({"replies": [{"id": "private", "state": "closed"}]}, None),
        ({"uncertain": "private"}, "queue_unavailable"),
    ],
)
def test_pause_warns_without_starting_or_leaking(tmp_path, data, warning):
    first = pause(tmp_path)
    ledger = (tmp_path / "runs.jsonl").read_bytes()
    runtime = FakeRuntime()
    outcome = cycle.run_once(
        tmp_path, tmp_path, lambda: decode(Snapshot, data), runtime, lambda: NOW
    )
    assert outcome.status == "paused" and outcome.resume_at == first.resume_at
    beat = (tmp_path / "heartbeat.json").read_text()
    assert json.loads(beat).get("warning") == warning
    assert "private" not in beat
    assert not runtime.calls and (tmp_path / "runs.jsonl").read_bytes() == ledger


def test_pause_timeout_keeps_gate_and_late_read_cannot_write(tmp_path, monkeypatch):
    pause(tmp_path)
    release = Event()
    monkeypatch.setattr(cycle, "PAUSE_READ_SECONDS", 0.05)

    def slow():
        release.wait(5)
        return Snapshot()

    try:
        outcome = cycle.run_once(tmp_path, tmp_path, slow, FakeRuntime(), lambda: NOW)
        assert outcome.status == "paused"
        assert (
            json.loads((tmp_path / "heartbeat.json").read_text())["warning"] == "queue_unavailable"
        )
    finally:
        release.set()


def test_paused_delivery_reads_local_state_without_sync(tmp_path, monkeypatch):
    ready(tmp_path)
    service, _ = setup(tmp_path)
    pause(tmp_path, demo.NOW)
    before = service.store.read()
    monkeypatch.setattr(service, "sync", lambda: pytest.fail("mailbox scan"))
    runtime = FakeRuntime()
    assert service.cycle(runtime).status == "paused"
    assert not runtime.calls and service.store.read() == before
    assert "warning" not in json.loads((tmp_path / "heartbeat.json").read_text())


def test_delivery_scans_even_when_research_is_stalled(tmp_path, monkeypatch):
    ready(tmp_path)
    service, _ = setup(tmp_path)
    queue = snapshot(draft())

    research = replace(queue, sendable_now=0, need_prospects=True, report_due=False)
    monkeypatch.setattr("sdr_core.delivery.cycle.build_queue", lambda *_, **kwargs: research)
    runtime = FakeRuntime()
    for _ in range(3):
        assert service.cycle(runtime).lane == Lane.RESEARCH
    before = service.store.read().revision
    assert service.cycle(runtime).status == "stalled"
    assert service.store.read().revision > before
    assert not runtime.calls


@pytest.mark.parametrize("automatic", [False, True], ids=["operator", "automatic"])
def test_quota_pause_with_reply_and_due_report(tmp_path, automatic, monkeypatch):
    ready(tmp_path)
    host, box = setup(tmp_path)
    host.dispatch("first")
    first = box.sent[0]
    profile = host.rules.profile
    day = profile.calendar.local_date(demo.NOW) + timedelta(days=1)
    now = datetime.combine(day, profile.report.at, profile.calendar.tz)
    host.clock = lambda: now
    box._clock = host.clock
    box.deliver(
        host.mail.sender,
        "INBOX",
        message_id="<question@glass-bay.example>",
        sender=(first.to,),
        to=(host.mail.sender,),
        date=now,
        in_reply_to=first.message_id,
        body="Could you send more details?",
        subject="Dining room",
    )
    host.sync()
    queue = build_queue(host.checked().crm, host.rules, now)
    assert queue.report_due and [row.state for row in queue.replies] == ["agent"]
    if automatic:
        host.report_mode = ReportMode.SEND
    paused = pause(tmp_path, now)
    (tmp_path / "capacity.json").write_text("invalid")
    monkeypatch.setattr(host, "sync", lambda: pytest.fail("unexpected ordinary scan"))
    ledger = (tmp_path / "runs.jsonl").read_bytes()
    runtime = FakeRuntime()
    for _ in range(2):
        outcome = host.cycle(runtime)
        assert outcome.status == "paused" and outcome.resume_at == paused.resume_at
        beat = json.loads((tmp_path / "heartbeat.json").read_text())
        assert beat["outcome"]["status"] == "paused" and beat["warning"] == "work_pending"
        assert not runtime.calls and (tmp_path / "runs.jsonl").read_bytes() == ledger
        crm = host.checked().crm
        assert build_queue(crm, host.rules, now).report_due is not automatic
        if automatic:
            assert len(box.sent) == 2 and box.sent[1].to == profile.owner.email
            assert crm.report_days == (day,)
        else:
            assert len(box.sent) == 1 and not crm.report_days
            assert not (tmp_path / "reports").exists()
