"""Offline batch admission and write boundaries."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from samples import research
from test_delivery_cycle import setup
from test_prospect_source import admit, candidate, execute, request
from test_qualification import AUTO, LATER, begun, configured, fail_second, rules, study
from test_quota import publish, sample
from test_sequence import BUYER, CHOICES, local
from test_sequence_integration import START

from sdr_core.adapters.prospect_source import SourceState, SourceStatus, stage
from sdr_core.adapters.runtime import FakeRuntime, RunResult
from sdr_core.core.codec import encode
from sdr_core.core.commands import Command, rebuild
from sdr_core.core.model import CommandRejected
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.delivery import cycle
from sdr_core.lanes.batches import Category, assign
from sdr_core.lanes.queue import PendingReply, ReplyState, Snapshot

NOW = local("2026-12-14 16:00")
CLASSIFY = {
    "type": "classify_prospect",
    "payload": {"segment": "restaurants", "evidence": "Menu on site"},
}
PARK = {"type": "park", "payload": {"reason": "Seasonal closure"}}


@pytest.fixture
def host(tmp_path):
    service, _ = setup(tmp_path, now=NOW)
    execute(service.store, "configure_operations", NOW, **encode(service.rules))
    (tmp_path / "active").touch()
    (tmp_path / "quota.json").write_text('{"enabled":true}')
    publish(tmp_path, sample(now=NOW))
    return service


def add(host, number=1, **changes):
    row = candidate(number)
    data = dict(
        name=row.name,
        sourceKey=row.key,
        country=row.country,
        website=row.website,
        contacts=[dict(email=row.emails[0])],
    )
    return execute(host.store, "add_prospect", NOW, **(data | changes)).result["prospectId"]


def answer(data):
    return FakeRuntime(RunResult(0, json.dumps(data)))


@pytest.mark.parametrize(
    ("short", "long", "count"),
    [(100, 70, 4), (69, 80, 2), (50, 50, 2), (49, 100, 1), (40, 33, 1), (39, 90, 0), (90, 32, 0)],
)
def test_current_observation_bounds_rows(host, tmp_path, short, long, count):
    for i in range(5):
        add(host, i)
    publish(tmp_path, sample(short, long, NOW))
    runtime = answer({})
    host.cycle(runtime)
    if not count:
        assert not runtime.calls
        return
    ((prompt, _, timeout, _),) = runtime.calls
    assert len(json.loads(prompt.splitlines()[-1])["rows"]) == count
    assert timeout == timedelta(minutes=5 if count == 1 else 20)
    assert "@" not in prompt


def test_rotation_ignores_replies_and_reminders(tmp_path):
    queue = Snapshot(to_classify=("c",), to_review=("r",), to_research=("a", "b"))
    sources = {"R-1": ("q", "w"), "R-2": ("z",)}
    batches = [assign(tmp_path, queue, 1, sources) for _ in range(8)]
    assert [b.category for b in batches] == list(Category) * 2
    assert [b.ids[0] for b in batches] == ["r", "q", "a", "c", "r", "z", "b", "c"]
    reply = PendingReply("message", ReplyState.AGENT)
    busy = replace(queue, reminders=("other",), replies=(reply,), uncertain=("sent",))
    assert assign(tmp_path, busy, 1, sources).ids == ("r",)


@pytest.mark.parametrize("damaged", [b"", b"{", b"\xff", b'{"last": "unknown"}'])
def test_a_damaged_cursor_starts_the_rotation_again(tmp_path, damaged):
    queue = Snapshot(to_classify=("c",), to_review=("r",))
    path = tmp_path / "research-cursor.json"
    path.write_bytes(damaged)
    assert [assign(tmp_path, queue, 1, {}).ids for _ in range(2)] == [("r",), ("c",)]


def test_partial_classification_then_research(host):
    pid = add(host)
    other = add(host, 2)
    manual = add(host, 3, sourceKey=None)
    runtime = answer({pid: CLASSIFY})
    assert host.cycle(runtime).status == "completed"
    snap = host.store.read()
    assert snap.crm.prospects[pid].segment == "restaurants"
    assert not snap.crm.prospects[other].segment and manual not in runtime.calls[0][0]
    assert host.cycle(answer({pid: PARK})).status == "completed"
    snap = host.store.read()
    assert pid in snap.crm.parked and rebuild(snap.ledger.values()) == snap.crm


@pytest.mark.parametrize(
    "bad",
    [
        {"type": "edit_prospect", "payload": {}},
        {"type": "park", "payload": {"prospectId": "other", "reason": "stop"}},
        {"type": "classify_prospect", "payload": {"segment": "music-schools", "evidence": "site"}},
        {"type": "classify_prospect", "payload": {"segment": "restaurants", "evidence": " "}},
        {"type": "record_dossier", "payload": {}},
    ],
)
def test_wrong_action_or_segment(host, bad):
    pid = add(host)
    assert host.cycle(answer({pid: bad})).status == "blocked"
    snap = host.store.read()
    assert not snap.crm.parked and not snap.crm.prospects[pid].segment


@pytest.mark.parametrize("text", ["not json at all", json.dumps({"other": PARK})])
def test_an_answer_that_loses_the_work_is_no_wait_for_the_alerts(host, monkeypatch, text):
    """Only the host's own answer says nothing is permitted: a lost batch is a fault."""
    judged = []
    monkeypatch.setattr(
        cycle.alert, "watch", lambda _, o, e=None, waiting=False: judged.append(waiting)
    )
    add(host)
    assert host.cycle(FakeRuntime(RunResult(0, text))).status == "blocked"
    assert judged == [False]


def test_extra_id_and_duplicate_key_reject_whole_response(host):
    pid = add(host)
    assert host.cycle(answer({pid: CLASSIFY, "other": PARK})).status == "blocked"
    pair = json.dumps({pid: CLASSIFY})[1:-1]
    assert host.cycle(FakeRuntime(RunResult(0, "{" + pair + "," + pair + "}"))).status == "blocked"
    assert not host.store.read().crm.prospects[pid].segment


@pytest.mark.parametrize("change", ["expiry", "suspend", "park", "quota", "stale"])
def test_reread_before_write(host, tmp_path, change):
    pid = add(host)
    runtime = answer({pid: CLASSIFY})
    run = runtime.run

    def intervene(*args):
        if change == "expiry":
            end = NOW + timedelta(minutes=20)
            host.clock = lambda: end
            publish(tmp_path, sample(now=end))
        if change == "suspend":
            (tmp_path / "active").unlink()
        if change == "park":
            execute(host.store, "park", NOW, prospectId=pid, reason="closed")
        if change == "quota":
            publish(tmp_path, sample(now=NOW, reached=True))
        if change == "stale":
            host.clock = lambda: NOW + timedelta(seconds=61)
        return run(*args)

    runtime.run = intervene
    assert host.cycle(runtime).status == "blocked"
    assert not host.store.read().crm.prospects[pid].segment


def test_source_scope_and_resume_in_delivery(host, tmp_path):
    state = SourceState(SourceStatus.DONE, candidates=(candidate(1), candidate(2)))
    stage(host.store, request(), state, NOW)
    publish(tmp_path, sample(40, 40, NOW))
    assert host.cycle(answer({"k2": admit(2)})).status == "blocked"
    assert host.cycle(answer({"k2": admit(2)})).status == "completed"
    assert not host.store.read().crm.prospects
    next_day = NOW + timedelta(days=1)
    host.clock = lambda: next_day
    publish(tmp_path, sample(now=next_day))
    runtime = answer({"k1": admit(1)})
    assert host.cycle(runtime).status == "completed"
    assert "k2" not in runtime.calls[0][0]
    snap = host.store.read()
    assert len(snap.crm.prospects) == 2 and snap.crm.prospecting[0].day == request().day


@pytest.mark.parametrize("kind", ["classify_prospect", "finish_source_lot", "start_extra_search"])
def test_host_only(kind):
    with pytest.raises(CommandRejected):
        Command.parse_untrusted({"type": kind})


def test_review_only_then_dossier(host, monkeypatch):
    from samples import research
    from test_decision_evidence import CHECKS, dossier, review
    from test_qualification import rules
    from test_sequence import CHOICES

    pid = add(host, name="Acme", segment="restaurants")
    execute(
        host.store,
        "record_dossier",
        NOW,
        prospectId=pid,
        research=encode(research()),
        choices=CHOICES | {"rooms": "none"},
    )
    policy = rules(
        lambda data: data.update(decision_evidence=dict(checks=CHECKS, reviews_per_day=5))
    )
    execute(host.store, "configure_operations", NOW, **encode(policy))
    host.rules = policy
    monkeypatch.setattr(type(policy), "load", lambda *_: policy)
    assert host.cycle(answer({pid: PARK})).status == "blocked"
    review_data = review(pid, dossierAt=NOW.isoformat())
    del review_data["prospectId"]
    runtime = answer({pid: {"type": "review_dossier", "payload": review_data}})
    assert host.cycle(runtime).status == "completed"
    assert host.store.read().crm.prospects[pid].current_review
    host.clock = lambda: NOW + timedelta(seconds=10)
    data = dossier(pid)
    del data["prospectId"]
    assert (
        host.cycle(answer({pid: {"type": "record_dossier", "payload": data}})).status == "completed"
    )
    snap = host.store.read()
    assert not snap.crm.prospects[pid].current_review
    assert rebuild(snap.ledger.values()) == snap.crm


def test_suppressed_last_survivor_closes_without_model(host):
    state = SourceState(SourceStatus.DONE, candidates=(candidate(1),))
    stage(host.store, request(), state, NOW)
    execute(
        host.store,
        "suppress_recipient",
        NOW,
        address=candidate(1).emails[0],
        reason="opt_out",
        evidence="Asked by phone",
    )
    runtime = FakeRuntime()
    assert host.cycle(runtime).status == "completed"
    assert not runtime.calls
    snap = host.store.read()
    assert not snap.crm.prospects and len(snap.crm.prospecting) == 1


def test_estimate_and_stale_heartbeat_cannot_authorize(host, tmp_path):
    pid = add(host)
    runtime = answer({pid: CLASSIFY})
    (tmp_path / "quota.json").unlink()
    (tmp_path / "heartbeat.json").write_text(json.dumps({"outcome": {"quota": sample(now=NOW)}}))
    assert host.cycle(runtime).status == "blocked"
    assert not runtime.calls and not host.store.read().crm.prospects[pid].segment


def held_host(tmp_path, profile=None):
    flow = begun(profile)
    fail_second(flow)
    now = local(LATER)
    service, _ = setup(tmp_path, now=now)
    service.rules = profile or service.rules
    for revision, entry in enumerate(flow.ledger.values()):
        service.store.execute(revision, entry.command)
    (tmp_path / "active").touch()
    (tmp_path / "quota.json").write_text('{"enabled":true}')
    publish(tmp_path, sample(now=now))
    dossier = dict(research=encode(research()), choices=CHOICES)
    return flow, service, answer({flow.buyer: {"type": "record_dossier", "payload": dossier}})


def test_a_held_follow_up_is_studied_and_goes_on(tmp_path):
    flow, service, runtime = held_host(tmp_path)
    assert host_queue(service)["followUps"] == []
    assert service.cycle(runtime).status == "completed"
    ((prompt, *_),) = runtime.calls
    (row,) = json.loads(prompt.splitlines()[-1])["rows"]
    assert row["prospectId"] == flow.buyer and row["hold"] == "failed_attempt"
    assert "@" not in prompt and "Always answer a row with hold" in prompt
    view = host_queue(service)
    assert view["toResearch"] == []
    assert [r["prospectId"] for r in view["followUps"]] == [flow.buyer]


def test_a_targeted_search_gets_its_gap_and_its_dossier_and_ends_when_nothing_is_found(
    tmp_path, monkeypatch
):
    from test_qualification import STRICT

    monkeypatch.setattr(OperationsProfile, "load", lambda *_: STRICT)
    flow = configured(STRICT)
    pid = flow.prospect(BUYER)
    study(flow, pid, START, access="generic")
    now = local("2027-02-01 10:10")
    service, _ = setup(tmp_path, now=now)
    for revision, entry in enumerate(flow.ledger.values()):
        service.store.execute(revision, entry.command)
    (tmp_path / "active").touch()
    (tmp_path / "quota.json").write_text('{"enabled":true}')
    publish(tmp_path, sample(now=now))
    same = dict(research=encode(research()), choices=CHOICES | {"access": "generic"})
    runtime = answer({pid: {"type": "record_dossier", "payload": same}})
    assert service.cycle(runtime).status == "completed"
    ((prompt, *_),) = runtime.calls
    (row,) = json.loads(prompt.splitlines()[-1])["rows"]
    assert row["missing"] == ["access"] and row["dossier"]["choices"]["access"] == "generic"
    assert "@" not in prompt and "Always answer a row with missing" in prompt
    view = host_queue(service)
    assert view["toResearch"] == [] and view["stopped"]["firstContact"] == {"parked": 1}


@pytest.mark.parametrize("found", ["before", "after the first read", "during"])
def test_mail_found_during_the_study_keeps_its_hold(tmp_path, monkeypatch, found):
    both = rules(lambda d: d["follow_up"].update(hold_after=["failed_attempt", "auto_reply"]))
    monkeypatch.setattr(OperationsProfile, "load", lambda *_: both)
    flow, service, runtime = held_host(tmp_path, both)
    start, model, study = service.clock(), runtime.run, cycle.research.run

    def away(at):
        mailboxes = both.profile.mailboxes
        mail = dict(id="away", direction="inbound", sender=BUYER, to=[mailboxes.send])
        mail |= dict(subject="Automatic reply", body="Pat no longer works here.", headers=AUTO)
        execute(service.store, "ingest_message", at, at=at.isoformat(), **mail)

    def begin(*args):
        read = service.checked

        def first_read():
            snap = read()
            service.checked = read
            away(start)
            service.clock = lambda: start + timedelta(seconds=1)
            return snap

        if found == "after the first read":
            service.checked = first_read
        return study(*args)

    def run(*args):
        if found == "during":
            away(start + timedelta(seconds=10))
        service.clock = lambda: start + timedelta(seconds=20)
        return model(*args)

    if found == "before":
        away(start - timedelta(seconds=10))
    monkeypatch.setattr(cycle.research, "run", begin)
    runtime.run = run
    assert service.cycle(runtime).status == "completed"
    view = host_queue(service)
    held = found != "before"
    assert [r["prospectId"] for r in view["followUps"]] == ([] if held else [flow.buyer])
    assert [r["hold"] for r in view["toResearch"]] == (["auto_reply"] if held else [])


def host_queue(service):
    return service._lane_queue(service.checked(), service.clock()).as_json()


def test_a_resumed_occasion_reaches_the_research_prompt(tmp_path, monkeypatch):
    from test_occasion_dates import DATED, at, day, flow_with, later

    monkeypatch.setattr(OperationsProfile, "load", lambda *_: DATED)
    flow, (pid,) = flow_with((START, later(115)))
    now = local(at(25))
    service, _ = setup(tmp_path, now=now)
    service.rules = DATED
    for revision, entry in enumerate(flow.ledger.values()):
        service.store.execute(revision, entry.command)
    (tmp_path / "active").touch()
    (tmp_path / "quota.json").write_text('{"enabled":true}')
    publish(tmp_path, sample(now=now))
    runtime = answer({})
    service.cycle(runtime)
    ((prompt, *_),) = runtime.calls
    (row,) = json.loads(prompt.splitlines()[-1])["rows"]
    assert (row["prospectId"], row["resume"], row["occasionDate"]) == (
        pid,
        "occasion_near",
        day(115),
    )
    assert "Always answer a row with resume" in prompt
    assert json.loads(prompt.splitlines()[-1])["occasion"]["windowDays"] == 90
