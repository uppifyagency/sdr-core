"""The daily report uses the host clock, journal and Sent folder without a model."""

from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from test_sequence import EXAMPLE, RULES

from sdr_core.adapters.mail.fake import FakeMailbox
from sdr_core.adapters.mail.imap_readonly import parse_message
from sdr_core.core.model import CommandRejected
from sdr_core.core.report import report, report_text
from sdr_core.core.store import Store
from sdr_core.delivery.binding import MailBinding
from sdr_core.delivery.cycle import Delivery, configure
from sdr_core.delivery.report import ReportMode, run_report
from sdr_core.lanes.cycle import State, _write
from sdr_core.lanes.queue import Lane

NOW = datetime(2026, 6, 15, 16, 30, tzinfo=UTC)
DAY = "2026-06-15"
SUBJECT = f"Daily report for {DAY}"
OWNER = RULES.profile.owner.email
SENDER = RULES.profile.mailboxes.send


@pytest.fixture
def setup(tmp_path):
    store = Store(tmp_path)
    configure(store, RULES, NOW)
    (tmp_path / "active").touch()
    box = FakeMailbox(lambda: NOW)
    host = Delivery(
        store, EXAMPLE, MailBinding(RULES.profile, box), lambda: NOW, report_mode=ReportMode.SEND
    )
    return host, box, tmp_path / "reports" / f"{DAY}.txt"


def cycle(host):
    runtime = Mock()
    runtime.run.side_effect = AssertionError("unexpected runtime call")
    result = host.cycle(runtime)
    assert not runtime.mock_calls
    return result


def pause(host):
    _write(host.store.directory / "cycle.json", State({}, NOW + timedelta(hours=1)))


@pytest.mark.parametrize("offset", [-1, 30, -1440])
def test_outside_workday_slot(setup, offset):
    host, box, path = setup
    host.clock = lambda: NOW + timedelta(minutes=offset)
    host.mail.fetch = Mock(side_effect=AssertionError)
    run_report(host)
    assert not path.exists() and not box.sent


def test_suspended_or_unconfigured(setup, tmp_path):
    host, box, path = setup
    host.mail.fetch = Mock(side_effect=AssertionError)
    (tmp_path / "active").unlink()
    assert cycle(host).status == "suspended"
    (tmp_path / "active").touch()
    host.report_mode = None
    pause(host)
    assert cycle(host).status == "paused"
    assert not path.exists() and not box.sent


def test_local_snapshot_precedes_mail_and_is_never_regenerated(setup, monkeypatch):
    host, box, path = setup
    host.report_mode = ReportMode.LOCAL
    with monkeypatch.context() as patch:
        patch.setattr(host.mail, "fetch", Mock(side_effect=AssertionError))
        run_report(host)
    first = path.read_text()
    assert "Mail: incomplete" in first and DAY in first
    host.sync()
    host.report_mode = ReportMode.SEND
    monkeypatch.setattr("sdr_core.delivery.report.report", Mock(side_effect=AssertionError))
    cycle(host)
    assert path.read_text() == box.sent[0].body == first


def test_freshness_and_unknown_inbound(setup):
    host, _box, path = setup
    host.clock = lambda: NOW - RULES.profile.caps.mailbox_freshness - timedelta(seconds=1)
    host.sync()
    data = report(host.checked().crm, RULES.profile, NOW)
    assert "Mail: current" in report_text(data, fresh=True)
    assert "Mail: incomplete" in report_text(data | {"inboundKnown": False}, fresh=True)
    host.clock = lambda: NOW
    run_report(host)
    assert "Mail: incomplete" in path.read_text()


def test_quarantine_keeps_report_incomplete(setup):
    host, box, path = setup
    box.deliver(SENDER, "INBOX")
    host.sync()
    cycle(host)
    assert "Mail: incomplete" in path.read_text()


def test_quota_pause_and_repeated_cycle(setup, monkeypatch):
    host, box, path = setup
    pause(host)
    fetch = host.mail.fetch

    def inspect(*args):
        assert path.is_file()
        assert cycle(host).status == "busy"
        return fetch(*args)

    monkeypatch.setattr(host.mail, "fetch", inspect)
    for _ in range(2):
        assert cycle(host).status == "paused"
    assert len(box.sent) == 1
    msg = box.sent[0]
    assert msg.to == OWNER and msg.sender == SENDER and msg.subject == SUBJECT
    assert DAY in msg.message_id
    assert host.checked().crm.report_days == (NOW.date(),)


def test_crash_after_accept_then_missing_and_late_evidence(setup, monkeypatch):
    host, box, _path = setup
    send = host.mail.send

    def crash(message):
        send(message)
        raise SystemExit

    monkeypatch.setattr(host.mail, "send", crash)
    with pytest.raises(SystemExit):
        cycle(host)
    assert not host.checked().crm.report_days
    # A new transport has no in-memory dedupe or Sent copy.
    empty = FakeMailbox(lambda: NOW)
    restarted = Delivery(
        Store(host.store.directory),
        EXAMPLE,
        MailBinding(RULES.profile, empty),
        lambda: NOW,
        report_mode=ReportMode.SEND,
    )
    for _ in range(2):
        assert cycle(restarted).lane != Lane.REPLIES
    assert not empty.sent and not restarted.checked().crm.report_days
    cycle(host)
    assert len(box.sent) == 1 and host.checked().crm.report_days == (NOW.date(),)


def test_receipt_without_copy_is_not_proof(setup, monkeypatch):
    host, _box, _path = setup
    send = Mock()
    monkeypatch.setattr(host.mail, "send", send)
    for _ in range(2):
        assert cycle(host).lane != Lane.REPLIES
    send.assert_called_once()
    assert not host.checked().crm.report_days
    host.report_mode = None
    assert cycle(host).lane == Lane.REPLIES


def sent(box, **changes):
    fields = dict(
        sender=(SENDER,),
        to=(OWNER,),
        subject=SUBJECT,
        message_id="<provider@example.test>",
        date=NOW,
    )
    box.deliver(SENDER, "Sent", **(fields | changes))


@pytest.mark.parametrize(
    "changes",
    [
        {"sender": (OWNER,)},
        {"to": (OWNER, SENDER)},
        {"to": (SENDER,)},
        {"cc": (SENDER,)},
        {"bcc": (SENDER,)},
        {"message_id": ""},
        {"subject": "Unexpected", "message_id": f"<report-{DAY}.{SENDER}>"},
    ],
)
def test_ambiguous_evidence_stops_dispatch(setup, changes):
    host, box, _path = setup
    sent(box, **changes)
    with pytest.raises(CommandRejected, match="ambiguous"):
        cycle(host)
    assert not host.checked().crm.report_days and not box.sent


def test_two_distinct_copies_across_pages(setup, monkeypatch):
    host, box, _path = setup
    monkeypatch.setattr("sdr_core.delivery.report.PAGE", 1)
    sent(box)
    sent(box, message_id="<second@example.test>")
    with pytest.raises(CommandRejected, match="ambiguous"):
        cycle(host)
    assert not host.checked().crm.report_days and not box.sent


def test_existing_copy_needs_no_local_attempt(setup):
    host, box, _path = setup
    sent(box)
    cycle(host)
    assert host.checked().crm.report_days == (NOW.date(),) and not box.sent


def test_stop_during_search(setup, tmp_path, monkeypatch):
    host, box, _path = setup
    fetch = host.mail.fetch

    def stop(*args):
        (tmp_path / "active").unlink()
        return fetch(*args)

    monkeypatch.setattr(host.mail, "fetch", stop)
    assert cycle(host).status == "suspended"
    assert not box.sent


@pytest.mark.parametrize(
    "extra",
    [
        "Cc:",
        "Bcc:",
        "TO: " + OWNER,
        "From: " + SENDER,
        "subject: duplicate",
        "Message-ID: <b@example.test>",
    ],
)
def test_imap_preserves_ambiguous_headers(extra):
    headers = (
        f"From: {SENDER}\r\nTo: {OWNER}\r\nSubject: {SUBJECT}\r\nMessage-ID: <a@example.test>\r\n"
    )

    def parsed(value):
        raw = (headers + value + "\r\n\r\n").encode()
        return parse_message(1, raw, len(raw), 100)

    assert not parsed("").ambiguous_headers
    assert parsed(extra).ambiguous_headers


@pytest.mark.parametrize("case", ["truncated", "second-subject", "second-id"])
def test_partial_or_hidden_proof_never_authorizes_a_send(setup, monkeypatch, case):
    from dataclasses import replace

    host, box, _path = setup
    raw = f"From: {SENDER}\r\nTo: {OWNER}\r\nMessage-ID: <provider@example.test>\r\n"
    if case == "truncated":
        raw += f"Subject: {SUBJECT}\r\n"
    elif case == "second-subject":
        raw += f"Subject: unrelated\r\nSubject: {SUBJECT}\r\n\r\n"
    else:
        raw += f"Subject: unrelated\r\nMessage-ID: <report-{DAY}.{SENDER}>\r\n\r\n"
    msg = parse_message(1, raw.encode(), len(raw) + 100, 100)
    sent(box)
    batch = host.mail.fetch(SENDER, "Sent", None, 100)
    monkeypatch.setattr(host.mail, "fetch", Mock(return_value=replace(batch, messages=(msg,))))
    with pytest.raises(CommandRejected, match=r"ambiguous|incomplete"):
        cycle(host)
    assert not box.sent and not host.checked().crm.report_days


def test_mail_failure_leaves_snapshot(setup, monkeypatch):
    host, box, path = setup
    monkeypatch.setattr(host.mail, "fetch", Mock(side_effect=OSError))
    with pytest.raises(OSError):
        cycle(host)
    assert path.is_file() and not box.sent


def test_window_expires_during_search(setup, monkeypatch):
    host, box, _path = setup
    fetch = host.mail.fetch

    def delayed(*args):
        host.clock = lambda: NOW + timedelta(minutes=30)
        return fetch(*args)

    monkeypatch.setattr(host.mail, "fetch", delayed)
    run_report(host)
    assert not box.sent
    host.clock = lambda: NOW
    monkeypatch.setattr(host.mail, "fetch", fetch)
    run_report(host)
    assert len(box.sent) == 1


@pytest.mark.parametrize("date", [datetime.min, datetime.max])
def test_report_of_a_day_with_mail_dated_near_the_calendar_limits(setup, date):
    host, box, path = setup
    zone = timezone(timedelta(hours=14 if date.year == 1 else -12))
    box.deliver(
        SENDER,
        "INBOX",
        message_id="<limit@nobody.example>",
        sender=("promo@nobody.example",),
        to=(SENDER,),
        date=date.replace(tzinfo=zone),
        subject="Hello",
        body="Hello",
    )
    host.sync()
    assert len(host.checked().crm.messages) == 1
    cycle(host)
    assert path.exists() and [m.subject for m in box.sent] == [SUBJECT]
    cycle(host)
    assert len(box.sent) == 1
