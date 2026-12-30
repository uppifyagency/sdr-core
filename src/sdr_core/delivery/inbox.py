"""Read each folder from its saved cursor. Quarantine what cannot be saved and keep going."""

from collections.abc import Mapping
from datetime import datetime, timedelta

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
from sdr_core.core.inbound import BOUNCE_SENDER, BOUNCE_SUBJECT, IngestMessage
from sdr_core.core.model import OPEN, CommandId, Direction, EmailAddress
from sdr_core.core.store import Store
from sdr_core.core.suppression import _mailbox

from .binding import MailBinding
from .copies import SentScan, close_from_copy, same_text
from .mail import (
    Hold,
    IncompleteMail,
    Receipts,
    aside_id,
    copy_id,
    ingest,
    thread_id,
    wire_id,
)

PAGE = 100
# An incomplete message that reads the same for this long, while others read, is set aside.
ASIDE_AFTER = timedelta(hours=1)


def _aside_sender(
    message: Message, folder: str, reason: Hold, ours: frozenset[str]
) -> EmailAddress | None:
    """The one sender of an incomplete inbound message. None keeps it in quarantine.

    A Sent copy is evidence of our own send. A possible delivery report names a failed
    recipient that only a whole reading can stop. A message without one valid sender
    names nobody to hold, and one from our own mailboxes names only its recipients.
    """
    if (
        folder == "Sent"
        or reason is not Hold.INCOMPLETE
        # Past a cut, another sender or a report type may hide: nothing proves who wrote it.
        or message.incomplete_headers
        or len(message.sender) != 1
        or message.delivery_status
        or message.delivery_report
        or BOUNCE_SENDER.search(message.sender[0])
        or any(BOUNCE_SUBJECT.search(s.lower()) for s in (message.subject, *message.extra_subjects))
    ):
        return None
    try:
        sender = EmailAddress(message.sender[0])
    except ValueError:
        return None
    return None if _mailbox(sender) in ours else sender


def _same_but_flag(earlier: Mapping, later: Mapping) -> bool:
    """A copy stored before `blindCopied` existed, read again with it: the first reading stands."""
    return (
        "blindCopied" in later
        and "blindCopied" not in earlier
        and {k: v for k, v in later.items() if k != "blindCopied"} == dict(earlier)
    )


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


def read_mail(
    store: Store, mail: MailBinding, now: datetime, confirmed: dict[str, str] | None = None
) -> int:
    """Return the number of new messages. Close open attempts from exact, unique Sent copies.

    Each attempt a person named in `confirmed` closes despite later events, or gets the reason
    it stayed open.

    The caller may certify freshness only when this returns and the quarantine is empty.
    """
    journal = Receipts(store.directory)
    ours = mail.ours
    inboxes = [(mailbox, "INBOX") for mailbox in mail.monitored]
    journal.align({(mail.sender, "Sent"), *inboxes}, store.read().ledger)
    retries = journal.quarantined()
    restarted = set()
    count = 0
    # Proof that a mailbox's reader works: it read some other message whole during this scan.
    # Each mailbox has its own connection, so one proves nothing about another.
    read: set[MailboxId] = set()

    def record(message: Message, direction: Direction, mailbox: MailboxId) -> Hold | None:
        nonlocal count
        try:
            if direction == Direction.OUTBOUND and message.sender != (mail.sender,):
                raise ValueError("unexpected sender in Sent")
            thread = journal.conversation(message) if direction == Direction.INBOUND else None
            snapshot = store.read()
            key = copy_id(message.message_id)
            prior = snapshot.crm.messages.get(key)
            if (
                prior
                and prior.direction != direction
                and prior.sender == mail.sender
                and mail.sender in prior.to + prior.cc
                and message.sender == (mail.sender,)
            ):
                # Mail the send mailbox wrote to itself sits in Sent and in the inbox.
                # The first copy read stands, and Sent is scanned first.
                return None
            # Later evidence must not change the command fingerprint on rescan.
            resolved = prior.thread_id if prior else thread_id(thread) if thread else None
            payload = ingest(message, direction, resolved)
            command = Command(CommandId(f"ingest:{key}"), "ingest_message", now, encode(payload))
            earlier = snapshot.ledger.get(command.command_id)
            if earlier and (
                _same_but_text(earlier.command.payload, command.payload)
                or _same_but_flag(earlier.command.payload, command.payload)
            ):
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
        if not message.body_truncated:
            read.add(mailbox)
        return None

    def works(mailbox: MailboxId, folder: str, validity: int) -> bool:
        """Without a whole reading in this scan, reread the first messages the CRM holds."""
        if mailbox in read:
            return True
        held = {
            uid
            for m, f, v, uid, _ in journal.quarantined()
            if (m, f, v) == (mailbox, folder, validity)
        }
        try:
            page = _page(mail, mailbox, folder, Cursor(validity, 0), 5)
        except UidValidityChanged:
            return False
        direction = Direction.OUTBOUND if folder == "Sent" else Direction.INBOUND
        known = store.read().crm.messages
        for message in page.messages:
            if message.uid not in held and copy_id(message.message_id) in known:
                record(message, direction, mailbox)
        return mailbox in read

    def set_aside(held: tuple, sender: EmailAddress) -> bool:
        """Save only the sender. The CRM holds its address and company for a person."""
        nonlocal count
        mailbox, folder, validity, uid, _ = held
        key = aside_id(mailbox, folder, validity, uid)
        if key in store.read().crm.messages:
            # Set aside before, and found again by a reread from the start: already in the CRM.
            return True
        payload = IngestMessage(
            key, Direction.INBOUND, sender, (), "", journal.first_seen(held, now), set_aside=True
        )
        command = Command(CommandId(f"ingest:{key}"), "ingest_message", now, encode(payload))
        try:
            result = store.execute(store.read().revision, command)
        except ValueError:
            return False
        count += int(not result.replayed)
        return True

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
                reason = record(message, direction, mailbox)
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
            journal.advance(mailbox, folder, batch.next_cursor, store.read().ledger, unsaved, now)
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
        message = page.messages[0] if page.messages and page.messages[0].uid == uid else None
        reason = record(message, direction, mailbox) if message else None
        # The stored reason counts too: a copy the CRM refused never leaves by itself.
        incomplete = reason and held[4] is Hold.INCOMPLETE
        sender = _aside_sender(message, folder, reason, ours) if incomplete else None
        if reason is None or (
            sender
            and now - journal.first_seen(held, now) >= ASIDE_AFTER
            and works(mailbox, folder, validity)
            and set_aside(held, sender)
        ):
            journal.release(held, store.read().ledger)

    # Last, so that an answer read by this same scan is already in the CRM.
    confirmed = {} if confirmed is None else confirmed
    for row in pending:
        copies = found[row.id]
        if len(copies) == 1:
            reason = close_from_copy(store, mail, row, copies[0], now, row.id in confirmed)
        else:
            reason = f"{len(copies)} Sent copies match" if copies else "no Sent copy matches"
            if evidence is not None and not copies:
                evidence.close_if_absent(store, journal, mail, row, now)
        if row.id in confirmed:
            confirmed[row.id] = reason or ""
    return count
