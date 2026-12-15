from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sdr_core.adapters.mail.fake import FakeMailbox
from sdr_core.core.commands import rebuild
from sdr_core.core.model import EmailAddress, Reply, SequenceStep, SuppressionReason
from sdr_core.core.store import Store
from sdr_core.core.suppression import is_suppressed
from sdr_core.delivery.binding import MailBinding
from sdr_core.delivery.inbox import read_mail
from sdr_core.delivery.mail import Receipts, copy_id, prepared
from sdr_core.profile import load_profile

NOW = datetime(2026, 9, 8, 8, tzinfo=UTC)
PROFILE = load_profile(Path("profiles/corvino-labs"))


def test_read_only_inbox_stops_outreach_and_replays(tmp_path):
    store = Store(tmp_path)
    fake = FakeMailbox()
    mail = MailBinding(PROFILE, fake)
    assert read_mail(store, mail, NOW) == 0
    recipient = PROFILE.mailboxes.read_only[0]
    fake.deliver(
        recipient,
        "INBOX",
        message_id="<stop@buyer.test>",
        sender=("pat@buyer.test",),
        to=(recipient,),
        body="Unsubscribe",
        date=NOW,
    )
    assert read_mail(store, mail, NOW) == 1
    assert read_mail(store, mail, NOW) == 0
    snapshot = store.read()
    assert snapshot.crm == rebuild(snapshot.ledger.values())
    assert (
        is_suppressed(snapshot.crm, EmailAddress("pat+web@buyer.test")) == SuppressionReason.OPT_OUT
    )
    fake.deliver(recipient, "INBOX", body="Stop")
    assert read_mail(store, mail, NOW) == 0
    assert store.read() == snapshot
    ((mailbox, folder, _, uid, reason),) = Receipts(tmp_path).quarantined()
    assert (mailbox, folder, uid, reason) == (recipient, "INBOX", 2, "incomplete")


def _open(tmp_path):
    from test_sequence import BUYER, Flow, local

    when = "2027-02-01 10:00"
    now = local(when)
    flow = Flow()
    prospect = flow.prospect(BUYER)
    flow.prepare("first", prospect, BUYER, 1, when)
    flow.sync(when)
    flow.reserve("first", when)
    store = Store(tmp_path)
    for i, entry in enumerate(flow.ledger.values()):
        store.execute(i, entry.command)
    fake = FakeMailbox(lambda: now)
    mail = MailBinding(PROFILE, fake)
    row = store.read().crm.outbox["first"]
    return store, now, row, fake, mail


@pytest.mark.parametrize("evidence", ["confirmed", "ambiguous", "unconfirmed"])
def test_crash_before_journaling_requires_unique_confirmed_sent_copy(tmp_path, evidence):
    store, now, row, fake, mail = _open(tmp_path)
    msg = prepared(mail.sender, row, None)
    if evidence != "unconfirmed":
        fake.send(msg)
    if evidence != "confirmed":
        fake.deliver(
            mail.sender,
            "Sent",
            message_id=msg.message_id,
            sender=(mail.sender,),
            to=(msg.to,),
            date=now,
            subject=msg.subject,
            body=msg.body,
        )
    read_mail(store, mail, now)
    journal = Receipts(tmp_path)
    store.execute(store.read().revision, journal.outcome(row, now))
    current = store.read().crm.outbox[row.id]
    assert current.status == ("sent" if evidence == "confirmed" else "unknown")
    assert len(fake.sent) == int(evidence != "unconfirmed")
    assert read_mail(store, mail, now) == 0


def test_restarted_mailbox_uses_inbound_id_for_answer_and_root_for_followup(tmp_path):
    store, now, row, _, mail = _open(tmp_path)
    first = mail.send(prepared(mail.sender, row, None))
    journal = Receipts(tmp_path)
    journal.save(row, first)
    store.execute(store.read().revision, journal.outcome(row, now))
    fake = FakeMailbox()
    later = now + timedelta(days=1)
    mail = MailBinding(PROFILE, fake)
    incoming = fake.deliver(
        mail.sender,
        "INBOX",
        message_id="<reply@buyer.test>",
        sender=(row.to,),
        to=(mail.sender,),
        date=later,
        subject="Re: Dining room",
        body="Can you tell us more?",
        references=(first.message_id,),
    )
    assert read_mail(store, mail, later) == 1
    assert read_mail(store, mail, later) == 0
    crm = Store(tmp_path).read().crm
    thread = crm.messages[copy_id(incoming.message_id)].thread_id
    assert thread == first.thread_id
    journal = Receipts(tmp_path)
    reply = replace(row, purpose=Reply(copy_id(incoming.message_id)), thread_id=thread)
    parent = journal.parent(crm, reply)
    wire = prepared(mail.sender, reply, parent)
    assert wire.thread.thread_id == thread and wire.thread.in_reply_to == incoming.message_id
    for step in (2, 3):
        follow = replace(row, purpose=SequenceStep(step), thread_id=thread)
        parent = journal.parent(crm, follow)
        assert prepared(mail.sender, follow, parent).thread.in_reply_to == first.message_id
    with pytest.raises(ValueError):
        journal.parent(crm, replace(reply, to="different@buyer.test"))


def test_truncated_sent_copy_cannot_prove_acceptance_even_when_text_matches(tmp_path):
    store, now, row, fake, mail = _open(tmp_path)
    fake.send(prepared(mail.sender, row, None))
    messages = fake._folders[mail.sender, "Sent"].messages
    messages[0] = replace(messages[0], body_truncated=True)
    assert read_mail(store, mail, now) == 0
    assert Receipts(tmp_path).get(row) is None
