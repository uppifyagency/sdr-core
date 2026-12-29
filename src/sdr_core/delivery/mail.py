"""Translate mail at the boundary. The CRM owns reservations, never the receipt journal."""

import hashlib
import json
import sqlite3
from collections.abc import Collection, Iterable
from contextlib import closing
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from sdr_core.adapters.mail.base import (
    MESSAGE_ID,
    Cursor,
    MailboxId,
    Message,
    PreparedMessage,
    SendReceipt,
    ThreadRef,
)
from sdr_core.adapters.mail.base import MessageId as WireId
from sdr_core.core.commands import Command, Ledger
from sdr_core.core.inbound import BOUNCE_SENDER, BOUNCE_SUBJECT, DeliveryStatus, IngestMessage
from sdr_core.core.model import (
    CommandId,
    CrmState,
    Direction,
    EmailAddress,
    MessageId,
    Outreach,
    OutreachStatus,
    Referral,
    Reply,
    SequenceStep,
    ThreadId,
)


class IncompleteMail(ValueError):
    """The adapter returned a message without the fields the CRM needs to judge it."""


def _digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def copy_id(wire: str) -> MessageId:
    # IMAP lists the stored RFC Message-ID, not Gmail's internal id or SMTP's DATA response.
    return MessageId("mail-" + _digest(wire))


def aside_id(mailbox: str, folder: str, validity: int, uid: int) -> MessageId:
    # Its own prefix: no Message-ID on the wire can name a message set aside.
    return MessageId("aside-" + _digest(mailbox, folder, str(validity), str(uid)))


def thread_id(value: str) -> ThreadId:
    # SMTP threads are bracketed RFC IDs. CRM IDs have a more restrictive alphabet.
    return ThreadId(value if ThreadId.PATTERN.fullmatch(value) else "smtp-" + _digest(value))


def ingest(message: Message, direction: Direction, thread: ThreadId | None = None) -> IngestMessage:
    """Without one sender, date and Message-ID there is no record to hold: quarantine.

    An incoming text that cannot be verified enters with no body, for a person to read in the
    mailbox. Rereading it gives the same result, so a hold would stop every send for good.
    A Sent copy is evidence of our own send and stays held. So does a possible delivery
    report: it may name a failed recipient that only a whole reading can stop.
    """
    if message.body_truncated and (
        message.delivery_status
        or message.delivery_report
        or any(BOUNCE_SENDER.search(sender) for sender in message.sender)
        or BOUNCE_SUBJECT.search(message.subject.lower())
    ):
        raise IncompleteMail("an unverified delivery report cannot certify a fresh mailbox")
    if (
        len(message.sender) != 1
        or not message.date
        or message.date.utcoffset() is None
        or message.incomplete_headers
        or message.extra_message_ids
        or (message.body_truncated and direction is not Direction.INBOUND)
        or not message.message_id
    ):
        raise IncompleteMail("incomplete mail cannot certify a fresh mailbox")
    return IngestMessage(
        id=copy_id(message.message_id),
        direction=direction,
        sender=EmailAddress(message.sender[0]),
        to=tuple(map(EmailAddress, message.to)),
        cc=tuple(map(EmailAddress, message.cc)),
        subject=message.subject,
        body="" if message.body_truncated else message.body,
        at=message.date,
        thread_id=thread,
        in_reply_to=copy_id(message.in_reply_to) if message.in_reply_to else None,
        references=tuple(map(copy_id, message.references)),
        headers=message.auto_headers,
        delivery_status=tuple(
            DeliveryStatus(EmailAddress(address), status)
            for address, status in message.delivery_status
        ),
        is_delivery_report=bool(message.delivery_status),
        body_unverified=message.body_truncated,
        blind_copied=bool(message.bcc) and message.to == message.sender and not message.cc,
    )


class Hold(StrEnum):
    """Why a scanned message is not in the CRM. A fixed code, never text from the message."""

    INCOMPLETE = "incomplete"  # the adapter could not read the whole message
    REJECTED = "rejected"  # the CRM refused the complete message


Held = tuple[MailboxId, str, int, int, Hold]  # mailbox, folder, UIDVALIDITY, UID, reason


def _anchor(ledger: Ledger) -> tuple[int, str]:
    last = max(ledger.values(), key=lambda entry: entry.revision, default=None)
    return (last.revision, last.command.command_id) if last else (0, "")


def _key(row: Outreach) -> str:
    attempt = row.attempts[-1]
    return _digest(row.id, attempt.id, attempt.reserved_at.isoformat(), row.content_hash)


def wire_id(sender: MailboxId, row: Outreach) -> WireId:
    return WireId(f"<{_key(row)}@{sender.split('@')[1]}>")


def prepared(sender: MailboxId, row: Outreach, first: SendReceipt | None) -> PreparedMessage:
    if row.status != OutreachStatus.SENDING or not row.attempts:
        raise ValueError("expected a reserved delivery")
    thread = None
    if isinstance(row.purpose, Reply) or (
        isinstance(row.purpose, SequenceStep)
        and row.purpose.number > 1
        and not row.purpose.first_recipient
    ):
        if not first or thread_id(first.thread_id) != row.thread_id:
            raise ValueError("missing or inconsistent parent message")
        thread = ThreadRef.after(first)
    return PreparedMessage(sender, row.to, row.subject, row.body, wire_id(sender, row), thread)


def _entry(row: Outreach, receipt: SendReceipt) -> tuple[str, str, str, str, str]:
    if not MESSAGE_ID.fullmatch(receipt.message_id) or not receipt.thread_id:
        raise ValueError("incomplete acceptance receipt")
    return (
        _key(row),
        _digest(receipt.provider_id),
        receipt.thread_id,
        receipt.message_id,
        receipt.accepted_at.isoformat(),
    )


def outcome(row: Outreach, receipt: SendReceipt | None, now: datetime) -> Command:
    """The one command for an open attempt, with a receipt or without."""
    if row.status not in (OutreachStatus.SENDING, OutreachStatus.UNKNOWN):
        raise ValueError("no open attempt")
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


class Receipts:
    """Durably remember acceptance before recording outcome. No body or raw SMTP diagnostic."""

    def __init__(self, directory: Path):
        self.path = directory / "receipts.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS report_attempts (day TEXT PRIMARY KEY)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS receipts (attempt TEXT PRIMARY KEY, "
                "provider TEXT, thread TEXT, wire TEXT UNIQUE, accepted TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS copies (attempt TEXT PRIMARY KEY, "
                "provider TEXT, thread TEXT, wire TEXT, accepted TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS inbound (id TEXT PRIMARY KEY, "
                "wire TEXT UNIQUE, thread TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS quarantine (mailbox TEXT, folder TEXT, "
                "validity INTEGER, uid INTEGER, reason TEXT, "
                "PRIMARY KEY (mailbox, folder, validity, uid))"
            )
            # When each hold was first seen. A message set aside after an hour needs it.
            db.execute(
                "CREATE TABLE IF NOT EXISTS held_since (mailbox TEXT, folder TEXT, "
                "validity INTEGER, uid INTEGER, since TEXT, "
                "PRIMARY KEY (mailbox, folder, validity, uid))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS cursors (mailbox TEXT, folder TEXT, "
                "validity INTEGER, uid INTEGER, revision INTEGER, anchor TEXT, "
                "PRIMARY KEY (mailbox, folder))"
            )

    def claim_report(self, day: str) -> bool:
        """Commit before dispatch. A crash or uncertain outcome never releases this day."""
        with closing(sqlite3.connect(self.path)) as db, db:
            return (
                db.execute("INSERT OR IGNORE INTO report_attempts VALUES (?)", (day,)).rowcount == 1
            )

    def align(self, folders: Collection[tuple[MailboxId, str]], ledger: Ledger) -> None:
        """Before a scan writes anything, drop every position this CRM cannot vouch for.

        A cursor names the newest ledger entry of the scan that saved it. A restored
        state.json lacks that entry, and with it the mail that scan ingested.
        """
        with closing(sqlite3.connect(self.path)) as db, db:
            anchors = db.execute("SELECT revision, anchor FROM cursors WHERE anchor != ''")
            if any(
                anchor not in ledger or ledger[anchor].revision != revision
                for revision, anchor in anchors.fetchall()
            ):
                db.execute("DELETE FROM cursors")
                db.execute("DELETE FROM quarantine")
            db.execute(
                "DELETE FROM held_since WHERE NOT EXISTS (SELECT 1 FROM quarantine q WHERE "
                "q.mailbox=held_since.mailbox AND q.folder=held_since.folder AND "
                "q.validity=held_since.validity AND q.uid=held_since.uid)"
            )
            for table in ("cursors", "quarantine", "held_since"):
                for mailbox, folder in db.execute(
                    f"SELECT DISTINCT mailbox, folder FROM {table}"
                ).fetchall():
                    if (mailbox, folder) not in folders:
                        # A folder that is no longer scanned can never release its holds.
                        db.execute(
                            f"DELETE FROM {table} WHERE mailbox=? AND folder=?", (mailbox, folder)
                        )

    def cursor(self, mailbox: MailboxId, folder: str) -> Cursor | None:
        with closing(sqlite3.connect(self.path)) as db:
            entry = db.execute(
                "SELECT validity, uid FROM cursors WHERE mailbox=? AND folder=?",
                (mailbox, folder),
            ).fetchone()
        return Cursor(*entry) if entry else None

    def advance(
        self,
        mailbox: MailboxId,
        folder: str,
        cursor: Cursor,
        ledger: Ledger,
        held: Iterable[tuple[int, Hold]],
        now: datetime | None = None,
    ) -> None:
        """Move past a saved page. Its unsaved messages enter quarantine in the same commit."""
        anchor = _anchor(ledger)
        held = list(held)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executemany(
                "INSERT OR REPLACE INTO quarantine VALUES (?, ?, ?, ?, ?)",
                [(mailbox, folder, cursor.uid_validity, uid, reason) for uid, reason in held],
            )
            if now is not None:
                db.executemany(
                    "INSERT OR IGNORE INTO held_since VALUES (?, ?, ?, ?, ?)",
                    [
                        (mailbox, folder, cursor.uid_validity, uid, now.isoformat())
                        for uid, _ in held
                    ],
                )
            db.execute(
                "INSERT OR REPLACE INTO cursors VALUES (?, ?, ?, ?, ?, ?)",
                (mailbox, folder, cursor.uid_validity, cursor.after_uid, *anchor),
            )

    def restart(self, mailbox: MailboxId, folder: str) -> None:
        """Forget a folder so the next page starts at its first message."""
        with closing(sqlite3.connect(self.path)) as db, db:
            for table in ("cursors", "quarantine", "held_since"):
                db.execute(f"DELETE FROM {table} WHERE mailbox=? AND folder=?", (mailbox, folder))

    def release(self, held: Held, ledger: Ledger) -> None:
        # A repaired message was ingested after the last page. A restore that loses
        # that write must invalidate the cursor even though its UID did not change.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE cursors SET revision=?, anchor=? "
                "WHERE mailbox=? AND folder=? AND validity=?",
                (*_anchor(ledger), *held[:3]),
            )
            for table in ("quarantine", "held_since"):
                db.execute(
                    f"DELETE FROM {table} WHERE mailbox=? AND folder=? AND validity=? AND uid=?",
                    held[:4],
                )

    def rotate(self, held: Held) -> None:
        """Move this hold to the back before I/O, even if the process dies during fetch."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR REPLACE INTO quarantine VALUES (?, ?, ?, ?, ?)", held)

    def first_seen(self, held: Held, now: datetime) -> datetime:
        """When a scan first held this message. A hold from an older journal starts now."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO held_since VALUES (?, ?, ?, ?, ?)",
                (*held[:4], now.isoformat()),
            )
            row = db.execute(
                "SELECT since FROM held_since "
                "WHERE mailbox=? AND folder=? AND validity=? AND uid=?",
                held[:4],
            ).fetchone()
        return datetime.fromisoformat(row[0])

    def held_since(self) -> tuple[datetime | None, ...]:
        """When each hold was first seen. None for a hold from an older journal."""
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute(
                "SELECT h.since FROM quarantine q LEFT JOIN held_since h ON "
                "h.mailbox=q.mailbox AND h.folder=q.folder AND h.validity=q.validity "
                "AND h.uid=q.uid"
            ).fetchall()
        return tuple(datetime.fromisoformat(r[0]) if r[0] else None for r in rows)

    def quarantined(self) -> tuple[Held, ...]:
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT * FROM quarantine ORDER BY rowid").fetchall()
        return tuple((MailboxId(m), f, v, u, Hold(r)) for m, f, v, u, r in rows)

    def conversation(self, message: Message) -> str | None:
        """Resolve only unambiguous references to observed messages."""
        with closing(sqlite3.connect(self.path)) as db:
            threads = {
                entry[0]
                for ref in {message.in_reply_to, *message.references}
                if ref
                for entry in db.execute(
                    "SELECT thread FROM receipts WHERE wire=? "
                    "UNION SELECT thread FROM inbound WHERE wire=?",
                    (ref, ref),
                )
            }
        return next(iter(threads)) if len(threads) == 1 else None

    def remember(self, message: Message, thread: str) -> None:
        if not MESSAGE_ID.fullmatch(message.message_id):
            raise ValueError("invalid inbound Message-ID")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO inbound VALUES (?, ?, ?)",
                (copy_id(message.message_id), message.message_id, thread),
            )

    def parent(self, crm: CrmState, row: Outreach) -> SendReceipt | None:
        if (
            isinstance(row.purpose, Referral)
            or row.purpose == SequenceStep(1)
            or (isinstance(row.purpose, SequenceStep) and row.purpose.first_recipient)
        ):
            return None
        if isinstance(row.purpose, Reply):
            msg = crm.messages.get(row.purpose.message_id)
            with closing(sqlite3.connect(self.path)) as db:
                entry = db.execute(
                    "SELECT thread, wire FROM inbound WHERE id=?", (row.purpose.message_id,)
                ).fetchone()
            if (
                msg
                and entry
                and msg.direction == Direction.INBOUND
                and msg.prospect_ids == (row.prospect_id,)
                and msg.sender == row.to
                and msg.thread_id == row.thread_id == thread_id(entry[0])
                and msg.id == copy_id(entry[1])
            ):
                return SendReceipt(msg.id, entry[0], WireId(entry[1]), msg.at)
        else:
            roots = [
                o
                for o in crm.outbox.values()
                if o.prospect_id == row.prospect_id
                and o.to == row.to
                and o.status == OutreachStatus.SENT
                and o.purpose == SequenceStep(1)
            ]
            if len(roots) == 1 and roots[0].attempts and roots[0].receipt:
                first = self.get(roots[0])
                if (
                    first
                    and thread_id(first.thread_id) == row.thread_id
                    and copy_id(first.message_id) == roots[0].receipt.provider_id
                ):
                    return first
        raise ValueError("missing or inconsistent parent message")

    def observe(self, row: Outreach, receipt: SendReceipt) -> None:
        """Note a Sent copy before its outcome. Alone it confirms nothing, so a process lost
        here leaves the attempt uncertain and the next scan judges it again."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR REPLACE INTO copies VALUES (?, ?, ?, ?, ?)", _entry(row, receipt))

    def settle(self, crm: CrmState) -> None:
        """Turn the noted copies that the CRM accepted into receipts. Forget the others."""
        with closing(sqlite3.connect(self.path)) as db, db:
            noted = {entry[0]: entry for entry in db.execute("SELECT * FROM copies")}
            if not noted:
                return
            for row in crm.outbox.values():
                entry = noted.get(_key(row)) if row.receipt else None
                if entry and row.receipt.provider_id == copy_id(entry[3]):
                    # A receipt saved by the sender itself stays as it is.
                    db.execute("INSERT OR IGNORE INTO receipts VALUES (?, ?, ?, ?, ?)", entry)
            db.execute("DELETE FROM copies")

    def save(self, row: Outreach, receipt: SendReceipt) -> None:
        entry = _entry(row, receipt)
        with closing(sqlite3.connect(self.path)) as db, db:
            # Dispatch and a concurrent Sent scan may observe the same acceptance.
            db.execute("INSERT OR IGNORE INTO receipts VALUES (?, ?, ?, ?, ?)", entry)
            if db.execute("SELECT * FROM receipts WHERE attempt=?", entry[:1]).fetchone() != entry:
                raise ValueError("conflicting acceptance receipt")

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
        return outcome(row, self.get(row), now)
