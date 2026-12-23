from dataclasses import replace
from datetime import UTC, datetime

import pytest

from sdr_core.adapters.mail.base import ThreadRef
from sdr_core.adapters.mail.fake import FakeMailbox
from sdr_core.adapters.mail.imap_readonly import parse_message
from sdr_core.core.codec import encode
from sdr_core.core.inbound import UNVERIFIED, classify
from sdr_core.core.model import Attempt, Direction, Outreach, OutreachStatus, SequenceStep
from sdr_core.delivery.mail import Receipts, copy_id, ingest, prepared, thread_id

NOW = datetime(2026, 9, 8, 8, tzinfo=UTC)
SENDER = "sender@studio.example"


def reserved(step):
    return Outreach(
        f"o{step}",
        "p",
        "buyer@client.test",
        "Subject",
        "Rendered\nFooter",
        SequenceStep(step),
        "hash",
        NOW,
        OutreachStatus.SENDING,
        (Attempt(f"a{step}", NOW),),
    )


def test_stored_wire_id_survives_restart_and_threads_both_steps(tmp_path):
    box = FakeMailbox(lambda: NOW)
    row = reserved(1)
    first = box.send(prepared(SENDER, row, None))
    stored = replace(
        first, provider_id="250 private diagnostic", message_id="<stored@studio.example>"
    )
    Receipts(tmp_path).save(row, stored)
    journal = Receipts(tmp_path)
    assert b"private diagnostic" not in journal.path.read_bytes()
    assert not journal.get(replace(row, content_hash="different"))
    for n in (2, 3):
        follow = replace(reserved(n), thread_id=thread_id(first.thread_id))
        with pytest.raises(ValueError):
            prepared(SENDER, follow, None)
        message = prepared(SENDER, follow, journal.get(row))
        assert message.thread == ThreadRef.after(stored)
        assert message.body == row.body
        assert box.send(message).thread_id == first.thread_id
    assert thread_id(first.message_id) != thread_id(stored.message_id)


def test_ingest_preserves_references_and_rejects_partial_messages():
    box = FakeMailbox(lambda: NOW)
    original = box.send(prepared(SENDER, reserved(1), None))
    sent = box.fetch(SENDER, "Sent", None, 1).messages[0]
    assert ingest(sent, Direction.OUTBOUND).id == copy_id(original.message_id)
    reply = box.deliver(
        SENDER,
        "INBOX",
        message_id="<reply@client.test>",
        sender=sent.to,
        to=sent.sender,
        date=NOW,
        in_reply_to=sent.message_id,
        references=(sent.message_id,),
        body="Unsubscribe",
    )
    incoming = ingest(reply, Direction.INBOUND)
    assert incoming.in_reply_to == copy_id(sent.message_id)
    assert incoming.references == (incoming.in_reply_to,)
    assert incoming.body == "Unsubscribe"
    for change in (
        {"sender": ()},
        {"date": None},
        {"message_id": ""},
        {"incomplete_headers": True},
    ):
        with pytest.raises(ValueError):
            ingest(replace(reply, **change), Direction.INBOUND)
    with pytest.raises(ValueError):
        ingest(replace(reply, extra_message_ids=("<other@client.test>",)), Direction.INBOUND)
    # Unverified text enters empty for a person to read. A Sent copy proves a send: held.
    cut = ingest(replace(reply, body_truncated=True), Direction.INBOUND)
    assert cut.body == "" and cut.body_unverified
    assert encode(incoming).keys() == encode(cut).keys() - {"bodyUnverified"}
    with pytest.raises(ValueError):
        ingest(replace(reply, body_truncated=True), Direction.OUTBOUND)


def test_reconcile_never_resends_or_guesses_failure(tmp_path):
    box = FakeMailbox(lambda: NOW)
    row = reserved(1)
    receipt = box.send(prepared(SENDER, row, None))
    # Crash between acceptance and receipt persistence. No negative evidence exists.
    journal = Receipts(tmp_path)
    unknown = journal.outcome(row, NOW)
    assert unknown.payload["outcome"] == "unknown" and unknown.payload["receipt"] is None
    journal.save(row, receipt)
    journal.save(row, receipt)
    with pytest.raises(ValueError, match="conflicting"):
        journal.save(row, replace(receipt, thread_id="another"))
    recovered = Receipts(tmp_path).outcome(replace(row, status=OutreachStatus.UNKNOWN), NOW)
    assert recovered.command_id != unknown.command_id
    assert recovered.payload["outcome"] == "sent"
    assert recovered.payload["receipt"]["providerId"] == copy_id(receipt.message_id)
    assert recovered.payload["receipt"]["threadId"] == receipt.thread_id
    assert recovered == journal.outcome(row, NOW)
    assert len(box.sent) == 1


def test_independent_fake_mailboxes_do_not_collide_across_contacts():
    one = reserved(1)
    other = replace(one, id="second", to="different@buyer.test")
    first = FakeMailbox().send(prepared(SENDER, one, None))
    second = FakeMailbox().send(prepared(SENDER, other, None))
    assert first.thread_id != second.thread_id


RAW = (
    b"From: Lee <lee@client.test>\r\nTo: agent@corvino.example\r\n"
    b"Subject: Away\r\nDate: Mon, 21 Dec 2026 10:00:00 +0100\r\n"
    b"Message-ID: <away@client.test>\r\n%s\r\n%s"
)


@pytest.mark.parametrize(
    ("headers", "body", "missing"),
    [
        (b"Content-Type: text/plain; charset=x-unknown\r\n", b"Back on 7 January", 0),
        (b"Content-Transfer-Encoding: base64\r\n", b"!!not base64!!", 0),
        (b"", b"Back on 7 January. Do not contact me again.", 3),
        (b"Content-Type: text/plain\r\nContent-Type: text/html\r\n", b"Back soon", 0),
    ],
    ids=["charset", "base64", "cut-fetch", "repeated-type"],
)
def test_a_text_the_reader_cannot_verify_enters_for_review(headers, body, missing):
    raw = RAW % (headers, body)
    message = parse_message(1, raw[: len(raw) - missing], len(raw), 10_000)
    assert message.body_truncated
    incoming = ingest(message, Direction.INBOUND)
    assert incoming.body == "" and incoming.body_unverified
    item = classify(incoming)
    assert (item.category, item.evidence, item.erasure_request) == (
        "needs_review",
        UNVERIFIED,
        None,
    )


@pytest.mark.parametrize(
    "change",
    [
        {"delivery_status": (("pat@glass-bay.example", "5.1.1"),)},
        {"sender": ("mailer-daemon@mx.client.test",)},
        {"subject": "Undeliverable: Quiet rooms"},
    ],
    ids=["status", "sender", "subject"],
)
def test_an_unverified_delivery_report_stays_held(change):
    raw = RAW % (b"Content-Type: text/plain; charset=x-unknown\r\n", b"Delivery failed")
    message = replace(parse_message(1, raw, len(raw), 10_000), **change)
    assert message.body_truncated
    with pytest.raises(ValueError):
        ingest(message, Direction.INBOUND)
    assert ingest(replace(message, body_truncated=False), Direction.INBOUND)


def test_a_report_whose_status_cannot_be_parsed_stays_held():
    head = (
        b'Content-Type: multipart/report; report-type=delivery-status; boundary="b"\r\n'
        b"Subject: Not delivered: Quiet rooms\r\n"
    )
    parts = (
        b"--b\r\nContent-Type: text/plain\r\n\r\nThe message was not delivered.\r\n"
        b"--b\r\nContent-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; mx.client.test"
        b"\r\n\r\nFinal-Recipient: rfc822; pat@glass-bay.example\r\n"
        b"Status: 5.1.1 (user unknown)\r\n--b--\r\n"
    )
    raw = (
        b"From: Mail system <system@client.test>\r\nTo: agent@corvino.example\r\n"
        b"Date: Mon, 21 Dec 2026 10:00:00 +0100\r\nMessage-ID: <dsn@client.test>\r\n"
        + head
        + b"\r\n"
        + parts
    )
    message = parse_message(1, raw, len(raw), 10_000)
    assert message.delivery_report and message.body_truncated and not message.delivery_status
    with pytest.raises(ValueError):
        ingest(message, Direction.INBOUND)

    # A read receipt is not a delivery report: unverified, it waits for review.
    receipt = raw.replace(b"report-type=delivery-status", b"report-type=disposition-notification")
    receipt = receipt.replace(b"Content-Type: text/plain", b"Content-Type: text/plain; charset=x-x")
    message = parse_message(1, receipt, len(receipt), 10_000)
    assert message.body_truncated and not message.delivery_report
    assert ingest(message, Direction.INBOUND).body_unverified
