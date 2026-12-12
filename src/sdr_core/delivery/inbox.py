"""Ingest complete pages before permitting the caller to certify mailbox freshness."""

from collections.abc import Iterator
from datetime import datetime

from sdr_core.adapters.mail.base import MailboxId, Message
from sdr_core.core.codec import encode
from sdr_core.core.commands import Command
from sdr_core.core.model import CommandId, Direction, OutreachStatus
from sdr_core.core.store import Store

from .binding import MailBinding
from .mail import Receipts, copy_id, ingest, thread_id, wire_id


def _messages(mail: MailBinding, mailbox: MailboxId, folder: str) -> Iterator[Message]:
    cursor = None
    while True:
        batch = mail.fetch(mailbox, folder, cursor, 100)
        if batch.mailbox != mailbox or batch.folder != folder:
            raise ValueError("unexpected source folder")
        yield from batch.messages
        if not batch.has_more:
            break
        if not batch.messages or batch.next_cursor == cursor:
            raise ValueError("mailbox scan made no progress")
        cursor = batch.next_cursor


def read_mail(store: Store, mail: MailBinding, now: datetime) -> int:
    """Rescan small folders. Reconcile only exact, unique and provider-confirmed copies."""
    journal = Receipts(store.directory)
    count = 0

    def record(message: Message, direction: Direction, thread: str | None = None) -> int:
        snapshot = store.read()
        key = copy_id(message.message_id)
        prior = snapshot.crm.messages.get(key)
        # Later evidence must not change the command fingerprint on rescan.
        resolved = prior.thread_id if prior else thread_id(thread) if thread else None
        payload = ingest(message, direction, resolved)
        command = Command(CommandId(f"ingest:{key}"), "ingest_message", now, encode(payload))
        result = store.execute(snapshot.revision, command)
        if thread and resolved == thread_id(thread):
            journal.remember(message, thread)
        return int(not result.replayed)

    pending = {
        wire_id(mail.sender, row): row
        for row in store.read().crm.outbox.values()
        if row.status in (OutreachStatus.SENDING, OutreachStatus.UNKNOWN) and not journal.get(row)
    }
    candidates: dict[str, Message | None] = {}
    for message in _messages(mail, mail.sender, "Sent"):
        if message.sender != (mail.sender,):
            raise ValueError("unexpected sender in Sent")
        if message.message_id in pending:
            key = message.message_id
            candidates[key] = None if key in candidates else message
        count += record(message, Direction.OUTBOUND)

    for key, message in candidates.items():
        row = pending[key]
        receipt = mail.receipt(key)
        if (
            message
            and receipt
            and receipt.message_id == key
            and message.to == (row.to,)
            and not message.cc
            and message.subject == row.subject
            and message.body == row.body
            and row.attempts[-1].reserved_at <= receipt.accepted_at <= now
        ):
            journal.save(row, receipt)

    for mailbox in mail.monitored:
        for message in _messages(mail, mailbox, "INBOX"):
            count += record(message, Direction.INBOUND, journal.conversation(message))
    return count
