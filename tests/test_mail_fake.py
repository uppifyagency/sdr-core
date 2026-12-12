from datetime import UTC, datetime

import pytest

from sdr_core.adapters.mail.base import (
    Cursor,
    MailboxId,
    MailError,
    MessageId,
    PreparedMessage,
    ThreadRef,
    UidValidityChanged,
    reply_subject,
)
from sdr_core.adapters.mail.fake import FakeMailbox

AGENT = MailboxId("agent@sender.example")
LEAD = "lead@buyer.example"
NOW = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)


def step(n: int, thread: ThreadRef | None = None) -> PreparedMessage:
    subject = "Offerta" if thread is None else reply_subject("Offerta")
    return PreparedMessage(
        AGENT, LEAD, subject, f"step {n}", MessageId(f"<step{n}@sender.example>"), thread
    )


def test_sending_the_same_message_twice_sends_it_once() -> None:
    mail = FakeMailbox(clock=lambda: NOW)
    first = mail.send(step(1))
    again = mail.send(step(1))
    assert again == first
    assert mail.sent == (step(1),)
    assert len(mail.fetch(AGENT, "Sent", None, 10).messages) == 1


def test_replies_stay_in_the_thread_of_the_first_step() -> None:
    mail = FakeMailbox(clock=lambda: NOW)
    r1 = mail.send(step(1))
    t2 = ThreadRef.after(r1)
    r2 = mail.send(step(2, t2))
    r3 = mail.send(step(3, ThreadRef.after(r2, t2)))
    other = mail.send(PreparedMessage(AGENT, LEAD, "Altro", "x", MessageId("<o@sender.example>")))
    assert r1.thread_id == r2.thread_id == r3.thread_id != other.thread_id

    sent = mail.fetch(AGENT, "Sent", None, 10).messages
    assert [m.message_id for m in sent] == [
        "<step1@sender.example>",
        "<step2@sender.example>",
        "<step3@sender.example>",
        "<o@sender.example>",
    ]
    assert sent[2].in_reply_to == "<step2@sender.example>"
    assert sent[2].references == ("<step1@sender.example>", "<step2@sender.example>")
    assert sent[2].subject == "Re: Offerta"


def test_fetch_pages_oldest_first_and_repeats_a_page_for_the_same_cursor() -> None:
    mail = FakeMailbox()
    for n in range(5):
        mail.deliver(AGENT, "INBOX", message_id=f"<in{n}@buyer.example>", sender=(LEAD,))

    first = mail.fetch(AGENT, "INBOX", None, 2)
    assert [m.message_id for m in first.messages] == ["<in0@buyer.example>", "<in1@buyer.example>"]
    assert first.has_more
    second = mail.fetch(AGENT, "INBOX", first.next_cursor, 2)
    assert mail.fetch(AGENT, "INBOX", first.next_cursor, 2) == second
    last = mail.fetch(AGENT, "INBOX", second.next_cursor, 2)
    assert [m.message_id for m in last.messages] == ["<in4@buyer.example>"]
    assert not last.has_more

    empty = mail.fetch(AGENT, "INBOX", last.next_cursor, 2)
    assert empty.messages == () and empty.next_cursor == last.next_cursor
    mail.deliver(AGENT, "INBOX", message_id="<late@buyer.example>")
    late = mail.fetch(AGENT, "INBOX", last.next_cursor, 2)
    assert [m.message_id for m in late.messages] == ["<late@buyer.example>"]


def test_a_new_uid_validity_rejects_old_cursors() -> None:
    mail = FakeMailbox()
    mail.deliver(AGENT, "INBOX", message_id="<a@buyer.example>")
    cursor = mail.fetch(AGENT, "INBOX", None, 10).next_cursor
    mail.reset_uid_validity(AGENT, "INBOX")
    with pytest.raises(UidValidityChanged):
        mail.fetch(AGENT, "INBOX", cursor, 10)
    fresh = mail.fetch(AGENT, "INBOX", None, 10)
    assert fresh.next_cursor.uid_validity != cursor.uid_validity
    assert [m.message_id for m in fresh.messages] == ["<a@buyer.example>"]


def test_fetch_from_a_folder_that_does_not_exist_fails() -> None:
    with pytest.raises(MailError):
        FakeMailbox().fetch(AGENT, "INBOX", Cursor(1, 0), 10)
