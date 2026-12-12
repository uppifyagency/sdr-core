from dataclasses import replace
from datetime import UTC, datetime

import pytest

from sdr_core.adapters.mail.base import ThreadRef
from sdr_core.adapters.mail.fake import FakeMailbox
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
    for change in ({"body_truncated": True}, {"sender": ()}, {"date": None}, {"message_id": ""}):
        with pytest.raises(ValueError):
            ingest(replace(reply, **change), Direction.INBOUND)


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
