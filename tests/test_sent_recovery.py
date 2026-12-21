"""Only a complete, authoritative Sent folder can prove a send never left."""

from datetime import timedelta

import pytest
from test_sent_copy import ADAPTERS, AGENT, BUYER, READERS, RULES, World, story

from sdr_core.core.commands import rebuild
from sdr_core.core.queue import build_queue
from sdr_core.delivery.binding import MailBinding


def open_attempt(tmp_path, monkeypatch, follow=False):
    world = World(tmp_path, monkeypatch, "gmail", lost=not follow)
    if follow:
        story(world, "1")
        world.wait(days=4)
        prepare(world, "second")
    world.provider.lost = True
    world.provider.files = False
    world.dispatch("second" if follow else "first")
    world.service.mail = MailBinding(
        RULES.profile, ADAPTERS["gmail"], READERS, authoritative_sent=True
    )
    world.scan()
    return world


def prepare(world, key):
    world.run(
        "prepare_step",
        outreachId=key,
        prospectId=world.pid,
        to=BUYER,
        step=2,
        body="A short note about the room.",
    )


def other(world, **changes):
    world.mail(sender=AGENT, folder="Sent", to="else@elsewhere.example", thread="abc")
    world.alter(**changes)


def test_absence_needs_time_and_later_mail_and_replays(tmp_path, monkeypatch):
    w = open_attempt(tmp_path, monkeypatch)
    w.wait(minutes=59)
    other(w)
    w.scan()
    assert w.row().status == "unknown"
    w.wait(minutes=1)
    w.scan()
    assert w.row().status == "failed"
    assert w.row().attempts[-1].later_sent_id
    w.scan()
    snapshot = w.store.read()
    assert rebuild(snapshot.ledger.values()) == snapshot.crm
    assert len(w.provider.sent) == 1
    assert (
        sum(
            e.command.type == "outcome" and e.result["status"] == "failed"
            for e in snapshot.ledger.values()
        )
        == 1
    )


@pytest.mark.parametrize(
    "case",
    [
        "empty",
        "early",
        "future",
        "to",
        "cc",
        "bcc",
        "skew",
        "unknown_date",
        "ambiguous",
        "no_thread",
        "disabled",
        "inbox",
    ],
)
def test_insufficient_evidence_keeps_attempt_open(tmp_path, monkeypatch, case):
    w = open_attempt(tmp_path, monkeypatch)
    reserved = w.now
    w.wait(hours=2)
    if case == "early":
        other(w, date=reserved)
    elif case == "future":
        other(w, date=w.now + timedelta(seconds=1))
    elif case != "empty":
        other(w)
        if case in ("to", "cc", "bcc"):
            other(w, **{case: (BUYER.replace("@", "+tag@"),)})
        elif case == "skew":
            other(w, to=(BUYER,), date=reserved - timedelta(minutes=10))
        elif case == "unknown_date":
            other(w, date=None)
        elif case == "ambiguous":
            other(w, ambiguous_headers=True)
        elif case == "no_thread":
            other(w, thread_id=None)
        elif case == "disabled":
            w.restart()
        elif case == "inbox":
            w.mail()
            w.provider.folders[(AGENT, "INBOX")][-1] = w.sent[-1]
    w.scan()
    assert w.row().status == "unknown"


@pytest.mark.parametrize("same_thread", [True, False])
def test_follow_up_can_be_prepared_again_only_after_proof(tmp_path, monkeypatch, same_thread):
    w = open_attempt(tmp_path, monkeypatch, follow=True)
    w.wait(hours=1)
    other(w, thread_id=w.row().thread_id if same_thread else "abc")
    w.scan()
    if same_thread:
        assert w.row("second").status == "unknown"
    else:
        assert w.row("second").status == "failed"
        due = build_queue(w.crm, RULES, w.now).as_json()["followUps"]
        assert [(r["prospectId"], r["step"]) for r in due] == [(w.pid, 2)]
        prepare(w, "retry")
        assert w.row("retry").status == "ready"


def test_partial_sent_scan_cannot_release_an_attempt(tmp_path, monkeypatch):
    from sdr_core.delivery import inbox

    w = open_attempt(tmp_path, monkeypatch)
    w.wait(hours=2)
    other(w)
    other(w, to=(BUYER,))
    monkeypatch.setattr(inbox, "PAGE", 1)
    fetch = w.provider.fetch

    def interrupt(mailbox, folder, cursor, limit):
        if folder == "Sent" and cursor:
            raise OSError("second page unavailable")
        return fetch(mailbox, folder, cursor, limit)

    monkeypatch.setattr(w.provider, "fetch", interrupt)
    with pytest.raises(OSError):
        w.scan()
    assert w.row().status == "unknown"
    monkeypatch.setattr(w.provider, "fetch", fetch)
    w.scan()
    assert w.row().status == "unknown"


def test_another_message_id_cannot_release_an_attempt_via_cli_or_api(tmp_path, monkeypatch):
    import json

    from test_sequence import EXAMPLE

    from sdr_core.cli import main
    from sdr_core.core.commands import Command, CommandRejected
    from sdr_core.delivery.mail import copy_id

    w = open_attempt(tmp_path, monkeypatch)
    w.wait(hours=2)
    other(w)
    w.restart()
    w.scan()
    payload = {
        "outreachId": "first",
        "attemptId": w.row().attempts[-1].id,
        "outcome": "failed",
        "laterSentId": copy_id(w.sent[-1].message_id),
    }
    with pytest.raises(ValueError):
        w.run("outcome", **payload)
    payload["sentAbsence"] = {
        "account": AGENT,
        "laterSentId": payload.pop("laterSentId"),
        "scannedFrom": w.now.isoformat(),
    }
    with pytest.raises(CommandRejected, match="trusted"):
        Command.parse_untrusted(
            {"commandId": "forged", "type": "outcome", "payload": payload, "at": w.now.isoformat()}
        )
    with pytest.raises(SystemExit) as exc:
        main(
            [
                "outcome",
                "--data-dir",
                str(tmp_path),
                "--profile",
                str(EXAMPLE),
                "--outreach-id",
                "first",
                "--payload",
                json.dumps(payload),
            ]
        )
    assert exc.value.code == 2
    assert w.row().status == "unknown"


def test_reply_to_missing_wire_copy_contradicts_absence(tmp_path, monkeypatch):
    w = open_attempt(tmp_path, monkeypatch)
    w.wait(hours=2)
    other(w)
    w.mail(answers=w.provider.sent[0].message_id)
    w.scan()
    assert w.row().status == "unknown"


def test_smtp_cannot_attest_to_sent_retention():
    with pytest.raises(ValueError, match="requires Gmail"):
        MailBinding(RULES.profile, ADAPTERS["smtp"], READERS, authoritative_sent=True)
