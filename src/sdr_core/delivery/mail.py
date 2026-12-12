"""Translate mail at the boundary. The CRM owns reservations, never the receipt journal."""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from sdr_core.adapters.mail.base import (
    MESSAGE_ID,
    MailboxId,
    Message,
    PreparedMessage,
    SendReceipt,
    ThreadRef,
)
from sdr_core.adapters.mail.base import MessageId as WireId
from sdr_core.core.commands import Command
from sdr_core.core.inbound import IngestMessage
from sdr_core.core.model import (
    CommandId,
    Direction,
    EmailAddress,
    MessageId,
    Outreach,
    OutreachStatus,
    SequenceStep,
    ThreadId,
)


def _digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def copy_id(wire: str) -> MessageId:
    # IMAP lists the stored RFC Message-ID, not Gmail's internal id or SMTP's DATA response.
    return MessageId("mail-" + _digest(wire))


def thread_id(value: str) -> ThreadId:
    # SMTP threads are bracketed RFC IDs. CRM IDs have a more restrictive alphabet.
    return ThreadId(value if ThreadId.PATTERN.fullmatch(value) else "smtp-" + _digest(value))


def ingest(message: Message, direction: Direction, thread: ThreadId | None = None) -> IngestMessage:
    if (
        len(message.sender) != 1
        or not message.date
        or message.date.utcoffset() is None
        or message.body_truncated
        or not message.message_id
    ):
        raise ValueError("incomplete mail cannot certify a fresh mailbox")
    return IngestMessage(
        id=copy_id(message.message_id),
        direction=direction,
        sender=EmailAddress(message.sender[0]),
        to=tuple(map(EmailAddress, message.to)),
        cc=tuple(map(EmailAddress, message.cc)),
        subject=message.subject,
        body=message.body,
        at=message.date,
        thread_id=thread,
        in_reply_to=copy_id(message.in_reply_to) if message.in_reply_to else None,
        references=tuple(map(copy_id, message.references)),
        headers=message.auto_headers,
    )


def _key(row: Outreach) -> str:
    attempt = row.attempts[-1]
    return _digest(row.id, attempt.id, attempt.reserved_at.isoformat(), row.content_hash)


def prepared(sender: MailboxId, row: Outreach, first: SendReceipt | None) -> PreparedMessage:
    if row.status != OutreachStatus.SENDING or not isinstance(row.purpose, SequenceStep):
        raise ValueError("expected a reserved sequence step")
    thread = None
    if row.purpose.number > 1:
        if not first or thread_id(first.thread_id) != row.thread_id:
            raise ValueError("missing or inconsistent step-one receipt")
        thread = ThreadRef.after(first)
    wire = WireId(f"<{_key(row)}@{sender.split('@')[1]}>")
    return PreparedMessage(sender, row.to, row.subject, row.body, wire, thread)


class Receipts:
    """Durably remember acceptance before recording outcome. No body or raw SMTP diagnostic."""

    def __init__(self, directory: Path):
        self.path = directory / "receipts.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS receipts (attempt TEXT PRIMARY KEY, "
                "provider TEXT, thread TEXT, wire TEXT UNIQUE, accepted TEXT)"
            )

    def save(self, row: Outreach, receipt: SendReceipt) -> None:
        if not MESSAGE_ID.fullmatch(receipt.message_id) or not receipt.thread_id:
            raise ValueError("incomplete acceptance receipt")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO receipts VALUES (?, ?, ?, ?, ?)",
                (
                    _key(row),
                    _digest(receipt.provider_id),
                    receipt.thread_id,
                    receipt.message_id,
                    receipt.accepted_at.isoformat(),
                ),
            )

    def get(self, row: Outreach) -> SendReceipt | None:
        with closing(sqlite3.connect(self.path)) as db:
            entry = db.execute(
                "SELECT provider, thread, wire, accepted FROM receipts WHERE attempt=?",
                (_key(row),),
            ).fetchone()
        if entry is None:
            return None
        provider, thread, wire, accepted = entry
        return SendReceipt(provider, thread, WireId(wire), datetime.fromisoformat(accepted))

    def outcome(self, row: Outreach, now: datetime) -> Command:
        """Reconcile only an open attempt. Missing evidence never means safe to retry."""
        if row.status not in (OutreachStatus.SENDING, OutreachStatus.UNKNOWN):
            raise ValueError("no open attempt")
        receipt = self.get(row)
        status = "sent" if receipt else "unknown"
        return Command(
            CommandId(f"outcome:{_key(row)}:{status}"),
            "outcome",
            now,
            {
                "outreachId": row.id,
                "attemptId": row.attempts[-1].id,
                "outcome": status,
                "receipt": {
                    "providerId": copy_id(receipt.message_id),
                    "threadId": thread_id(receipt.thread_id),
                    "acceptedAt": receipt.accepted_at.isoformat(),
                }
                if receipt
                else None,
            },
        )
