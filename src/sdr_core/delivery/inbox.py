"""Read each folder from its saved cursor. Quarantine what cannot be saved and keep going."""

from datetime import datetime

from sdr_core.adapters.mail.base import (
    MESSAGE_ID,
    Batch,
    Cursor,
    MailboxId,
    Message,
    UidValidityChanged,
)
from sdr_core.core.codec import encode
from sdr_core.core.commands import Command
from sdr_core.core.model import CommandId, Direction, OutreachStatus
from sdr_core.core.store import Store

from .binding import MailBinding
from .mail import Hold, IncompleteMail, Receipts, copy_id, ingest, thread_id, wire_id

PAGE = 100


def _page(
    mail: MailBinding, mailbox: MailboxId, folder: str, cursor: Cursor | None, limit: int
) -> Batch:
    """Refuse a page that would let the cursor skip, repeat or lose a message."""
    batch = mail.fetch(mailbox, folder, cursor, limit)
    if batch.mailbox != mailbox or batch.folder != folder:
        raise ValueError("unexpected source folder")
    after = cursor.after_uid if cursor else 0
    uids = [message.uid for message in batch.messages]
    if (
        (cursor and batch.next_cursor.uid_validity != cursor.uid_validity)
        or uids != sorted(set(uids))
        or any(uid <= after for uid in uids)
        or batch.next_cursor.after_uid != (uids[-1] if uids else after)
        or (batch.has_more and not uids)
    ):
        raise ValueError("mailbox scan made no progress")
    return batch


def read_mail(store: Store, mail: MailBinding, now: datetime) -> int:
    """Return the number of new messages. Reconcile only exact, unique, confirmed copies.

    The caller may certify freshness only when this returns and the quarantine is empty.
    """
    journal = Receipts(store.directory)
    inboxes = [(mailbox, "INBOX") for mailbox in mail.monitored]
    journal.align({(mail.sender, "Sent"), *inboxes}, store.read().ledger)
    count = 0

    def record(message: Message, direction: Direction) -> Hold | None:
        nonlocal count
        try:
            if direction == Direction.OUTBOUND and message.sender != (mail.sender,):
                raise ValueError("unexpected sender in Sent")
            thread = journal.conversation(message) if direction == Direction.INBOUND else None
            snapshot = store.read()
            key = copy_id(message.message_id)
            prior = snapshot.crm.messages.get(key)
            # Later evidence must not change the command fingerprint on rescan.
            resolved = prior.thread_id if prior else thread_id(thread) if thread else None
            payload = ingest(message, direction, resolved)
            command = Command(CommandId(f"ingest:{key}"), "ingest_message", now, encode(payload))
            result = store.execute(snapshot.revision, command)
            # A reply whose Message-ID cannot go on the wire is saved but cannot be answered.
            if (
                thread
                and resolved == thread_id(thread)
                and MESSAGE_ID.fullmatch(message.message_id)
            ):
                journal.remember(message, thread)
        except IncompleteMail:
            return Hold.INCOMPLETE
        except ValueError:
            return Hold.REJECTED
        count += int(not result.replayed)
        return None

    pending = {
        wire_id(mail.sender, row): row
        for row in store.read().crm.outbox.values()
        if row.status in (OutreachStatus.SENDING, OutreachStatus.UNKNOWN) and not journal.get(row)
    }
    candidates: dict[str, Message | None] = {}

    def scan(mailbox: MailboxId, folder: str, direction: Direction, whole: bool) -> None:
        # A first scan and a whole rescan find their own quarantine again.
        cursor = None if whole else journal.cursor(mailbox, folder)
        if cursor is None:
            journal.restart(mailbox, folder)
        try:
            # Retry what earlier scans left behind. A message that has gone leaves quarantine.
            for held in journal.quarantined():
                if held[:2] != (mailbox, folder):
                    continue
                at = Cursor(held[2], held[3] - 1)
                found = [
                    m for m in _page(mail, mailbox, folder, at, 1).messages if m.uid == held[3]
                ]
                if not found or record(found[0], direction) is None:
                    journal.release(held)
            batch = _page(mail, mailbox, folder, cursor, PAGE)
        except UidValidityChanged:
            # The old UIDs name other messages now. The ledger drops what it already holds.
            journal.restart(mailbox, folder)
            batch = _page(mail, mailbox, folder, None, PAGE)
        while True:
            unsaved = []
            for message in batch.messages:
                if folder == "Sent" and message.message_id in pending:
                    key = message.message_id
                    candidates[key] = None if key in candidates else message
                reason = record(message, direction)
                if reason:
                    unsaved.append((message.uid, reason))
            # The page is in the ledger, so a crash from here on rereads nothing it needs.
            journal.advance(mailbox, folder, batch.next_cursor, store.read().ledger, unsaved)
            if not batch.has_more:
                break
            batch = _page(mail, mailbox, folder, batch.next_cursor, PAGE)

    # An attempt without a receipt needs every Sent copy in view to prove one is unique.
    scan(mail.sender, "Sent", Direction.OUTBOUND, bool(pending))
    for key, message in candidates.items():
        row = pending[key]
        receipt = mail.receipt(key)
        if (
            message
            and receipt
            and receipt.message_id == key
            and message.sender == (mail.sender,)
            and message.to == (row.to,)
            and not message.cc
            and message.subject == row.subject
            and message.body == row.body
            and row.attempts[-1].reserved_at <= receipt.accepted_at <= now
        ):
            journal.save(row, receipt)

    for mailbox, folder in inboxes:
        scan(mailbox, folder, Direction.INBOUND, False)
    return count
