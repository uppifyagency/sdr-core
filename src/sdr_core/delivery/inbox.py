"""Ingest complete pages before permitting the caller to certify mailbox freshness."""

from datetime import datetime

from sdr_core.core.codec import encode
from sdr_core.core.commands import Command
from sdr_core.core.model import CommandId, Direction
from sdr_core.core.store import Store

from .binding import MailBinding
from .mail import copy_id, ingest


def read_mail(store: Store, mail: MailBinding, now: datetime) -> int:
    """Small installations can rescan folders. Command replay deduplicates across restarts."""
    count = 0
    folders = [(box, "INBOX", Direction.INBOUND) for box in mail.monitored]
    folders.append((mail.sender, "Sent", Direction.OUTBOUND))
    for mailbox, folder, direction in folders:
        cursor = None
        while True:
            batch = mail.fetch(mailbox, folder, cursor, 100)
            if batch.mailbox != mailbox or batch.folder != folder:
                raise ValueError("unexpected source folder")
            for message in batch.messages:
                if direction == Direction.OUTBOUND and message.sender != (mail.sender,):
                    raise ValueError("unexpected sender in Sent")
                snapshot = store.read()
                payload = ingest(message, direction)
                command = Command(
                    CommandId(f"ingest:{copy_id(message.message_id)}"),
                    "ingest_message",
                    now,
                    encode(payload),
                )
                count += int(not store.execute(snapshot.revision, command).replayed)
            if not batch.has_more:
                break
            if not batch.messages or batch.next_cursor == cursor:
                raise ValueError("mailbox scan made no progress")
            cursor = batch.next_cursor
    return count
