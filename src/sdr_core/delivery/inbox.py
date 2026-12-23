"""Read each folder from its saved cursor. Quarantine what cannot be saved and keep going."""

from collections.abc import Mapping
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
from sdr_core.core.model import OPEN, CommandId, Direction
from sdr_core.core.store import Store

from .binding import MailBinding
from .copies import SentScan, close_from_copy, same_text
from .mail import Hold, IncompleteMail, Receipts, copy_id, ingest, thread_id, wire_id

PAGE = 100


def _same_but_text(earlier: Mapping, later: Mapping) -> bool:
    """The same message read once with its text and once without: nothing else differs."""
    if bool(earlier.get("bodyUnverified")) == bool(later.get("bodyUnverified")):
        return False
    drop = {"body", "bodyUnverified"}
    return {k: v for k, v in earlier.items() if k not in drop} == {
        k: v for k, v in later.items() if k not in drop
    }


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
        type(batch.has_more) is not bool
        or (cursor and batch.next_cursor.uid_validity != cursor.uid_validity)
        or len(uids) > limit
        or batch.next_cursor.uid_validity <= 0
        or uids != sorted(set(uids))
        or any(uid <= after for uid in uids)
        or batch.next_cursor.after_uid != (uids[-1] if uids else after)
        or (batch.has_more and not uids)
    ):
        raise ValueError("mailbox scan made no progress")
    return batch


def read_mail(store: Store, mail: MailBinding, now: datetime) -> int:
    """Return the number of new messages. Close open attempts from exact, unique Sent copies.

    The caller may certify freshness only when this returns and the quarantine is empty.
    """
    journal = Receipts(store.directory)
    inboxes = [(mailbox, "INBOX") for mailbox in mail.monitored]
    journal.align({(mail.sender, "Sent"), *inboxes}, store.read().ledger)
    retries = journal.quarantined()
    restarted = set()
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
            earlier = snapshot.ledger.get(command.command_id)
            if earlier and _same_but_text(earlier.command.payload, command.payload):
                # A text cut once and whole later, or the reverse: the first reading stands.
                # An unverified one already holds its sequence until a person reads it.
                # Any other difference is a conflicting copy and the CRM refuses it.
                return None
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

    crm = store.read().crm
    journal.settle(crm)
    pending = [row for row in crm.outbox.values() if row.status in OPEN and not journal.get(row)]
    evidence = SentScan() if pending and mail.authoritative_sent else None
    found: dict[str, list[Message]] = {row.id: [] for row in pending}

    def scan(mailbox: MailboxId, folder: str, direction: Direction, whole: bool) -> None:
        # A first scan and a whole rescan find their own quarantine again.
        cursor = None if whole else journal.cursor(mailbox, folder)
        try:
            batch = _page(mail, mailbox, folder, cursor, PAGE)
        except UidValidityChanged:
            # The old UIDs name other messages now. The ledger drops what it already holds.
            cursor = None
            batch = _page(mail, mailbox, folder, None, PAGE)
        if cursor is None:
            restarted.add((mailbox, folder))
            journal.restart(mailbox, folder)
        while True:
            unsaved = []
            for message in batch.messages:
                reason = record(message, direction)
                if folder == "Sent":
                    if evidence is not None:
                        evidence.observe(message, pending, now)
                    for row in pending:
                        if message.message_id == wire_id(mail.sender, row) or same_text(
                            message, row
                        ):
                            found[row.id].append(message)
                if reason:
                    unsaved.append((message.uid, reason))
            # The page is in the ledger, so a crash from here on rereads nothing it needs.
            journal.advance(mailbox, folder, batch.next_cursor, store.read().ledger, unsaved)
            if not batch.has_more:
                break
            batch = _page(mail, mailbox, folder, batch.next_cursor, PAGE)

    # An attempt without a receipt needs every Sent copy in view to prove one is unique.
    scan(mail.sender, "Sent", Direction.OUTBOUND, bool(pending))
    for mailbox, folder in inboxes:
        scan(mailbox, folder, Direction.INBOUND, False)

    # New arrivals in every mailbox come first. Retry only the previous scan's holds.
    for held in retries:
        mailbox, folder, validity, uid, _ = held
        if (mailbox, folder) in restarted:
            continue
        journal.rotate(held)
        page = _page(mail, mailbox, folder, Cursor(validity, uid - 1), 1)
        direction = Direction.OUTBOUND if folder == "Sent" else Direction.INBOUND
        if (
            not page.messages
            or page.messages[0].uid != uid
            or record(page.messages[0], direction) is None
        ):
            journal.release(held, store.read().ledger)

    # Last, so that an answer read by this same scan is already in the CRM.
    for row in pending:
        if len(found[row.id]) == 1:
            close_from_copy(store, mail, row, found[row.id][0], now)
        elif evidence is not None and not found[row.id]:
            evidence.close_if_absent(store, journal, mail, row, now)
    return count
