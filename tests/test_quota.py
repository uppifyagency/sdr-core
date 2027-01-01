"""Only synthetic local samples and fake runtimes."""

import json
from datetime import timedelta

import pytest
from test_capacity import CONTACTS, FOLLOW, REPLY, RESEARCH, configure, record, tick
from test_lane_cycle import NOW

from sdr_core.adapters.runtime import FakeRuntime, RunResult
from sdr_core.lanes.capacity import Band
from sdr_core.lanes.queue import Lane
from sdr_core.lanes.quota import capacity
from sdr_core.lanes.usage import LEDGER, append


def sample(short=90, long=90, now=NOW, reached=False):
    return {
        "observedAt": now.isoformat(),
        "limitReached": reached,
        "windows": [
            {
                "minutes": minutes,
                "usedPercent": 100 - left,
                "resetsAt": (now + timedelta(minutes=minutes)).isoformat(),
            }
            for minutes, left in [(10080, long), (300, short)]
        ],
    }


def publish(root, data):
    (root / "quota-sample.json").write_text(json.dumps(data))


@pytest.fixture
def host(tmp_path):
    configure(tmp_path)
    append(tmp_path, record())
    (tmp_path / "quota.json").write_text('{"enabled":true}')
    return tmp_path


@pytest.mark.parametrize(
    ("short", "long", "band", "keep"),
    [
        (50, 50, "normal", True),
        (49, 50, "reduced", True),
        (50, 49, "reduced", True),
        (40, 33, "reduced", True),
        (39, 90, "replies", True),
        (90, 32, "replies", True),
        (36, 32, "replies", True),
        (35, 90, "replies", False),
        (90, 31, "replies", False),
        (0, 100, "replies", False),
    ],
)
def test_thresholds(host, short, long, band, keep):
    publish(host, sample(short, long))
    runtime = FakeRuntime()
    outcome = tick(host, RESEARCH, runtime=runtime)
    assert outcome.band == band
    assert outcome.quota.continue_research is keep
    assert json.loads((host / "heartbeat.json").read_text())["outcome"]["quota"] == {
        "observedAt": NOW.isoformat(),
        "shortRemaining": short,
        "longRemaining": long,
        "limitReached": False,
        "shortReset": (NOW + timedelta(minutes=300)).isoformat(),
        "longReset": (NOW + timedelta(minutes=10080)).isoformat(),
    }
    if band == "replies":
        assert not runtime.calls
        assert tick(host, FOLLOW).status == "reserved"
    else:
        assert runtime.calls[0][2] == timedelta(minutes=5 if band == "reduced" else 20)
        later = NOW + timedelta(minutes=10)
        publish(host, sample(short, long, later))
        assert tick(host, RESEARCH, later).status == (
            "reserved" if band == "reduced" else "completed"
        )
        assert tick(host, CONTACTS, later).lane == Lane.OUTREACH
    assert tick(host, REPLY).lane == Lane.REPLIES


@pytest.mark.parametrize(
    "config",
    [
        "",
        "null",
        "{}",
        '{"enabled":1}',
        '{"enabled":true,"enabled":false}',
        '{"enabled":true,"extra":0}',
    ],
)
def test_bad_config_never_uses_estimate(host, config):
    publish(host, sample())
    (host / "quota.json").write_text(config)
    assert capacity(host, NOW) == (Band.UNKNOWN, None)


def test_opt_out_and_missing_sample(host):
    assert capacity(host, NOW) == (Band.UNKNOWN, None)
    publish(host, sample(0))
    assert capacity(host, NOW)[0] == Band.REPLIES
    (host / "quota.json").write_text('{"enabled":false}')
    assert capacity(host, NOW) == (Band.NORMAL, None)
    (host / "quota.json").unlink()
    assert capacity(host, NOW) == (Band.NORMAL, None)


@pytest.mark.parametrize(
    "change",
    [
        {"usedPercent": True},
        {"usedPercent": 1.0},
        {"usedPercent": -1},
        {"usedPercent": 101},
        {"minutes": 300},
        {"minutes": 60},
        {"resetsAt": NOW.isoformat()},
        {"resetsAt": (NOW + timedelta(days=7, seconds=1)).isoformat()},
        {"resetsAt": NOW.replace(tzinfo=None).isoformat()},
    ],
)
def test_bad_window(host, change):
    data = sample()
    data["windows"][0].update(change)
    publish(host, data)
    assert capacity(host, NOW) == (Band.UNKNOWN, None)


def test_invalid_sample_and_stall_cannot_unlock_outreach(host):
    for data in [None, sample() | {"windows": sample()["windows"][:1]}, sample(reached=0)]:
        publish(host, data)
        assert capacity(host, NOW) == (Band.UNKNOWN, None)
    (host / "quota-sample.json").write_text('{"private":')
    for _ in range(3):
        outcome = tick(host, REPLY)
        assert outcome.lane == Lane.REPLIES and outcome.band == Band.UNKNOWN
    assert tick(host, REPLY).status == "stalled"
    assert "quota" not in json.loads((host / "heartbeat.json").read_text())["outcome"]


def test_freshness(host):
    publish(host, sample())
    assert capacity(host, NOW + timedelta(seconds=60))[0] == Band.NORMAL
    assert capacity(host, NOW + timedelta(seconds=60, microseconds=1))[0] == Band.UNKNOWN
    assert capacity(host, NOW - timedelta(microseconds=1))[0] == Band.UNKNOWN


def test_retry_reads_new_sample_and_respects_pauses(host):
    publish(host, sample())
    runtime = FakeRuntime(RunResult(1, stderr="network"))
    assert tick(host, RESEARCH, runtime=runtime).status == "failed"
    publish(host, sample(reached=True))
    retry = tick(host, RESEARCH, runtime=runtime)
    assert retry.status == "reserved" and not retry.quota.continue_research
    assert len(runtime.calls) == 1
    runtime.result = RunResult(1, stderr="429 quota")
    assert tick(host, REPLY, runtime=runtime).status == "failed"
    reset = NOW + timedelta(hours=1)
    publish(host, sample(now=reset - timedelta(seconds=1)))
    assert tick(host, REPLY, reset - timedelta(seconds=1)).status == "paused"
    assert tick(host, RESEARCH, reset).band == Band.UNKNOWN
    publish(host, sample(now=reset))
    assert tick(host, RESEARCH, reset).status == "completed"
    ledger = (host / LEDGER).read_bytes()
    (host / "active").unlink()
    assert tick(host, REPLY, reset).status == "suspended"
    assert (host / LEDGER).read_bytes() == ledger


def test_quota_change_after_reservation_does_not_interrupt_send(tmp_path, monkeypatch):
    from test_delivery_cycle import ready, setup

    from sdr_core.delivery import demo

    ready(tmp_path)
    service, box = setup(tmp_path)
    (tmp_path / "quota.json").write_text('{"enabled":true}')
    runtime = FakeRuntime()
    assert service.cycle(runtime).status == "reserved"
    publish(tmp_path, sample(now=demo.NOW))
    original = service.store.execute

    def execute(rev, command):
        result = original(rev, command)
        if command.type == "reserve":
            publish(tmp_path, sample(now=demo.NOW, reached=True))
        return result

    monkeypatch.setattr(service.store, "execute", execute)
    assert service.cycle(runtime).status == "completed"
    assert len(box.sent) == 1 and not runtime.calls
    assert capacity(tmp_path, demo.NOW)[0] == Band.REPLIES
