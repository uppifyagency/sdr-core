import contextlib
import json
import multiprocessing
import os
import shutil
from dataclasses import replace
from datetime import timedelta

import pytest
from test_sequence import EXAMPLE, RULES

from sdr_core.adapters.mail.fake import FakeMailbox
from sdr_core.adapters.runtime import FakeRuntime, RunResult
from sdr_core.cli import main
from sdr_core.core.commands import Command, CommandRejected, rebuild
from sdr_core.core.sequence import content_hash
from sdr_core.core.store import RevisionConflict, Store
from sdr_core.delivery import demo
from sdr_core.delivery.binding import MailBinding
from sdr_core.delivery.cycle import Delivery
from sdr_core.delivery.mail import Receipts, copy_id
from sdr_core.lanes.queue import Lane

OTHER = "front@other.example"


def setup(directory, profile=EXAMPLE, now=demo.NOW):
    store = Store(directory)
    box = FakeMailbox(lambda: now)
    service = Delivery(store, profile, MailBinding(RULES.profile, box), lambda: now)
    return service, box


def start(directory):
    demo.seed(Store(directory), RULES)
    (directory / "active").touch()


def ready(directory):
    start(directory)
    store = Store(directory)
    pid = next(iter(store.read().crm.prospects))
    payload = json.loads(demo.offline().result.stdout)["payload"]
    store.execute(
        3,
        Command(
            "ready",
            "prepare_step",
            demo.NOW,
            {
                **payload,
                "prospectId": pid,
                "to": "pat@glass-bay.example",
                "step": 1,
                "outreachId": "first",
            },
        ),
    )


def test_quickstart_twice_and_ledger(tmp_path, capsys):
    args = ["demo", "--data-dir", str(tmp_path), "--profile", str(EXAMPLE)]
    for count in (1, 0):
        assert main(args) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["status"] == "sent" and data["sentCount"] == 1
        assert data["threadId"] and data["dispatched"] == count
    snap = Store(tmp_path).read()
    assert rebuild(snap.ledger.values()) == snap.crm
    assert [
        e.command.type
        for e in snap.ledger.values()
        if e.command.type in {"prepare_step", "reserve", "outcome"}
    ] == ["prepare_step", "reserve", "outcome"]
    (row,) = snap.crm.outbox.values()
    assert row.thread_id == data["threadId"] and len(row.attempts) == 1


def test_reuse_ready_and_reject_replayed_reserve(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    runtime = demo.offline()
    assert service.cycle(runtime).status == "completed"
    assert not runtime.calls
    snap = service.store.read()
    row = snap.crm.outbox["first"]
    assert row.body == box.sent[0].body and row.body.count(RULES.profile.agent.name) == 1
    assert row.content_hash == content_hash(row.to, row.subject, row.body)
    (command,) = (e.command for e in snap.ledger.values() if e.command.type == "reserve")
    assert service.store.execute(0, command).replayed
    with pytest.raises(CommandRejected):
        service.dispatch("first")
    assert len(box.sent) == 1


def _race(directory, barrier, results):
    service, box = setup(directory)
    barrier.wait(timeout=20)
    with contextlib.suppress(CommandRejected, RevisionConflict):
        service.dispatch("first")
    results.put(len(box.sent))


def test_concurrent_processes_can_dispatch_only_once(tmp_path):
    ready(tmp_path)
    ctx = multiprocessing.get_context("spawn")
    barrier, results = ctx.Barrier(2), ctx.Queue()
    children = [ctx.Process(target=_race, args=(tmp_path, barrier, results)) for _ in range(2)]
    for child in children:
        child.start()
    for child in children:
        child.join(30)
        assert child.exitcode == 0
    assert sorted(results.get(timeout=2) for _ in children) == [0, 1]
    row = Store(tmp_path).read().crm.outbox["first"]
    assert row.status == "sent" and len(row.attempts) == 1


def _crash(directory, after):
    service, _ = setup(directory)
    original = Receipts.save

    def stop(self, row, receipt):
        if after:
            original(self, row, receipt)
        os._exit(73)

    Receipts.save = stop
    service.dispatch("first")


@pytest.mark.parametrize("after", [False, True])
def test_actual_process_loss_before_outcome(tmp_path, after):
    ready(tmp_path)
    child = multiprocessing.get_context("spawn").Process(target=_crash, args=(tmp_path, after))
    child.start()
    child.join(30)
    assert child.exitcode == 73
    service, box = setup(tmp_path)
    before = service.store.read()
    assert before.crm.outbox["first"].status == "sending"
    (previous,) = (e.command for e in before.ledger.values() if e.command.type == "reserve")
    assert service.store.execute(0, previous).replayed
    service.store.execute(before.revision, replace(previous, command_id="another"))
    for _ in range(2):
        service.cycle(demo.offline())
        with pytest.raises(CommandRejected):
            service.dispatch("first")
    assert not box.sent
    snap = service.store.read()
    assert snap.crm.outbox["first"].status == ("sent" if after else "unknown")
    assert snap.crm == rebuild(snap.ledger.values())


@pytest.mark.parametrize("change", ["profile", "crm", "suspend"])
def test_change_after_reserve_stops_dispatch(tmp_path, monkeypatch, change):
    profile = tmp_path / "profile"
    shutil.copytree(EXAMPLE, profile)
    ready(tmp_path)
    service, box = setup(tmp_path, profile)
    original = service.store.execute

    def execute(rev, command):
        result = original(rev, command)
        if command.type == "reserve":
            if change == "profile":
                path = profile / "profile.toml"
                path.write_text(path.read_text().replace("Corvino Labs", "Another Studio"))
            elif change == "crm":
                original(
                    result.revision,
                    Command(
                        "stop",
                        "suppress_recipient",
                        demo.NOW,
                        {
                            "address": "pat@glass-bay.example",
                            "reason": "opt_out",
                            "evidence": "STOP",
                        },
                    ),
                )
            else:
                (tmp_path / "active").unlink()
        return result

    monkeypatch.setattr(service.store, "execute", execute)
    with pytest.raises((CommandRejected, RevisionConflict)):
        service.dispatch("first")
    assert not box.sent
    assert service.reconcile("first") == "unknown"


def test_opt_out_during_drafting_and_suspension(tmp_path):
    start(tmp_path)
    service, box = setup(tmp_path)
    runtime = demo.offline()
    (tmp_path / "active").unlink()
    assert service.cycle(runtime).status == "suspended"
    assert not runtime.calls
    (tmp_path / "active").touch()

    def run(*args):
        box.deliver(
            service.mail.sender,
            "INBOX",
            message_id="<stop@glass-bay.example>",
            sender=("pat@glass-bay.example",),
            to=(service.mail.sender,),
            date=demo.NOW,
            body="Unsubscribe",
        )
        return runtime.result

    runtime.run = run
    with pytest.raises(CommandRejected):
        service.cycle(runtime)
    assert not box.sent
    (row,) = service.store.read().crm.outbox.values()
    assert row.status == "stopped"


def test_model_never_controls_clock_or_other_lanes(tmp_path):
    start(tmp_path)
    service, box = setup(tmp_path)
    for payload in (
        '{"type":"reserve","payload":{"body":"x"}}',
        '{"type":"prepare_step","at":"2030","payload":{"body":"x"}}',
    ):
        with pytest.raises(ValueError):
            service.cycle(FakeRuntime(RunResult(0, payload)))
    assert not service.store.read().crm.outbox and not box.sent
    assert service.cycle(demo.offline()).lane == Lane.OUTREACH
    snap = service.store.read()
    assert all(e.command.at == demo.NOW for e in snap.ledger.values())
    runtime = demo.offline()
    assert service.cycle(runtime).lane == Lane.RESEARCH and not runtime.calls


def test_reply_lane_uses_actual_inbound_id(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    service.dispatch("first")
    later = demo.NOW + timedelta(days=1)
    service.clock = lambda: later
    box._clock = service.clock
    incoming = box.deliver(
        service.mail.sender,
        "INBOX",
        message_id="<reply@glass-bay.example>",
        sender=(box.sent[0].to,),
        to=(service.mail.sender,),
        date=later,
        in_reply_to=box.sent[0].message_id,
        body="Can you tell us more?",
        subject="Dining room",
    )
    runtime = demo.offline()
    assert service.cycle(runtime).lane == Lane.REPLIES
    snap = service.store.read()
    service.store.execute(
        snap.revision,
        Command(
            "reply",
            "prepare_reply",
            later,
            {
                "outreachId": "answer",
                "prospectId": snap.crm.outbox["first"].prospect_id,
                "messageId": copy_id(incoming.message_id),
                "body": "We can suggest a layout.",
                "to": box.sent[0].to,
            },
        ),
    )
    assert service.cycle(runtime).status == "completed"
    assert not runtime.calls and box.sent[1].thread.in_reply_to == incoming.message_id


def test_followups_on_real_queue_keep_first_receipt_across_restarts(tmp_path):
    start(tmp_path)
    service, first = setup(tmp_path)
    service.cycle(demo.offline())
    root = first.sent[0]
    for days in (4, 11):
        service, box = setup(tmp_path, now=demo.NOW + timedelta(days=days))
        assert service.cycle(demo.offline()).status == "completed"
        assert ("last note" in box.sent[0].body) == (days == 11)
        assert box.sent[0].thread.in_reply_to == root.message_id
        assert box.sent[0].thread.references == (root.message_id,)
    snap = service.store.read()
    assert len({r.thread_id for r in snap.crm.outbox.values()}) == 1
    assert len({r.attempts[0].id for r in snap.crm.outbox.values()}) == 3
    assert rebuild(snap.ledger.values()) == snap.crm


def test_cli_manual_steps_and_adapter_only_outcome(tmp_path, capsys, monkeypatch):
    from sdr_core.delivery import cli

    class Clock:
        @staticmethod
        def now(tz):
            return demo.NOW

    monkeypatch.setattr(cli, "datetime", Clock)
    args = ["--data-dir", str(tmp_path), "--profile", str(EXAMPLE)]

    def run(command, *extra):
        assert main([command, *args, *extra]) == 0
        return json.loads(capsys.readouterr().out)

    assert run("configure")["digest"] == RULES.digest
    assert run("cycle")["status"] == "suspended"
    store = Store(tmp_path)
    demo.seed(store, RULES)
    assert run("ingest") == {"ingested": 0, "quarantined": 0, "held": []}
    assert main(["activate", "--state-dir", str(tmp_path)]) == 0
    capsys.readouterr()
    pid = next(iter(store.read().crm.prospects))
    payload = json.loads(demo.offline().result.stdout)["payload"]
    result = run(
        "prepare",
        "--payload",
        json.dumps(
            {
                **payload,
                "outreachId": "one",
                "prospectId": pid,
                "step": 1,
                "to": "pat@glass-bay.example",
            }
        ),
    )
    assert result["status"] == "ready"
    assert run("reserve", "--outreach-id", "one")["status"] == "sent"
    assert run("outcome", "--outreach-id", "one")["status"] == "sent"
    assert main(["reserve", *args, "--outreach-id", "one"]) == 2
    assert main(["demo", *args]) == 2
    with pytest.raises(SystemExit):
        main(["outcome", *args, "--outreach-id", "one", "--payload", "{}"])
    assert len(store.read().crm.outbox["one"].attempts) == 1
    for days in (4, 11):
        monkeypatch.setattr(Clock, "now", lambda tz, offset=days: demo.NOW + timedelta(days=offset))
        assert run("cycle")["status"] == "completed"
    assert len({r.thread_id for r in store.read().crm.outbox.values()}) == 1
    assert len(store.read().crm.outbox) == 3


def test_demo_runtime_will_not_forward_any_other_brief(tmp_path):
    with pytest.raises(ValueError, match="built-in example"):
        demo.DemoRuntime().run("anything else", tmp_path, timedelta(seconds=1))


def test_reply_lane_sends_the_ready_answer_behind_one_without_a_draft(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    service.dispatch("first")
    later = demo.NOW + timedelta(days=1)
    service.clock = box._clock = lambda: later
    sender = service.mail.sender
    other = dict(name="Other", country="IT", segment="restaurants", contacts=[{"email": OTHER}])
    service.store.execute(
        service.store.read().revision, Command("other", "add_prospect", later, other)
    )
    open_question = box.deliver(
        sender,
        "INBOX",
        message_id="<early@other.example>",
        sender=(OTHER,),
        to=(sender,),
        date=later - timedelta(hours=1),
        body="Who are you?",
        subject="Dining room",
    )
    incoming = box.deliver(
        sender,
        "INBOX",
        message_id="<reply@glass-bay.example>",
        sender=(box.sent[0].to,),
        to=(sender,),
        date=later,
        in_reply_to=box.sent[0].message_id,
        body="Can you tell us more?",
        subject="Dining room",
    )
    runtime = demo.offline()
    assert service.cycle(runtime).status == "blocked"
    snap = service.store.read()
    payload = {
        "outreachId": "answer",
        "prospectId": snap.crm.outbox["first"].prospect_id,
        "messageId": copy_id(incoming.message_id),
        "body": "We can suggest a layout.",
        "to": box.sent[0].to,
    }
    service.store.execute(snap.revision, Command("reply", "prepare_reply", later, payload))
    rows = service._lane_queue(service.checked(), later).details["replies"]
    assert [(r["id"], r["preparedId"]) for r in rows if r["state"] == "agent"] == [
        (copy_id(open_question.message_id), None),
        (copy_id(incoming.message_id), "answer"),
    ]
    assert service.cycle(runtime).status == "completed"
    assert not runtime.calls and box.sent[1].thread.in_reply_to == incoming.message_id
    assert service.cycle(runtime).status in {"blocked", "stalled"} and len(box.sent) == 2
