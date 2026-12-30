"""Reconcile open attempts from Sent copies or a complete scan of authoritative Sent."""

from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from sdr_core.adapters.mail.base import Message
from sdr_core.core.commands import Command
from sdr_core.core.model import (
    OPEN,
    CommandId,
    CommandRejected,
    Direction,
    Outreach,
    OutreachStatus,
)
from sdr_core.core.reservation import undisturbed
from sdr_core.core.store import RevisionConflict, Store
from sdr_core.core.suppression import _mailbox

from .binding import MailBinding
from .mail import Receipts, _key, copy_id, outcome, prepared, thread_id, wire_id


def _text(body: str) -> str:
    # MIME ends lines with CRLF and adds a final one.
    return body.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")


def same_text(copy: Message, row: Outreach) -> bool:
    """The same recipient, subject and body, dated from the reservation on."""
    return (
        copy.to == (row.to,)
        and copy.subject == row.subject
        and _text(copy.body) == _text(row.body)
        and copy.date is not None
        and copy.date.utcoffset() is not None
        # A Date header has no fractions of a second.
        and copy.date >= row.attempts[-1].reserved_at.replace(microsecond=0)
    )


def close_from_copy(
    store: Store,
    mail: MailBinding,
    row: Outreach,
    copy: Message,
    now: datetime,
    confirmed: bool = False,
) -> str | None:
    """Record the send as accepted if `copy`, the only candidate in Sent, proves it and nothing
    else happened to the prospect since the reservation, or a person `confirmed` it.
    Otherwise change nothing and return why."""
    journal = Receipts(store.directory)
    snapshot = store.read()
    row = snapshot.crm.outbox[row.id]
    if row.status not in OPEN or journal.get(row):
        return "the attempt has a local receipt or is closed"
    if journal.quarantined():
        return "a message is held in quarantine"
    try:
        parent = journal.parent(snapshot.crm, row)
        sent = prepared(mail.sender, replace(row, status=OutreachStatus.SENDING), parent)
    except ValueError:
        return "the message it answers is unknown"
    if (
        not same_text(copy, row)
        or copy.date > now
        or copy.sender != (mail.sender,)
        or copy.cc
        or copy.bcc
        or copy.ambiguous_headers
        or copy.in_reply_to != (sent.thread.in_reply_to if sent.thread else "")
        or copy.references != (sent.thread.references if sent.thread else ())
    ):
        return "the Sent copy differs from the stored message"
    receipt = mail.recovered(sent, copy)
    if receipt is None or (sent.thread and receipt.thread_id != sent.thread.thread_id):
        return "the Sent copy has no provider evidence or another thread"
    accepted = max(receipt.accepted_at.astimezone(UTC), row.attempts[-1].reserved_at)
    receipt = replace(receipt, accepted_at=accepted)
    if not undisturbed(
        snapshot.crm,
        snapshot.ledger,
        row,
        copy_id(receipt.message_id),
        thread_id(receipt.thread_id),
        confirmed,
    ):
        return "the copy is not this prospect's alone" if confirmed else "the prospect changed"
    journal.observe(row, receipt)
    # The revision is the one just judged. A write in between, or a refusal by the CRM, leaves
    # the attempt open and must not stop the scan.
    try:
        store.execute(snapshot.revision, outcome(row, receipt, now))
    except (RevisionConflict, CommandRejected):
        return "the CRM changed during the check"
    finally:
        journal.settle(store.read().crm)
    return None


class SentScan:
    """Evidence from this full traversal only. A conflicting copy always wins."""

    def __init__(self):
        self.blocked: set[str] = set()
        self.seen: set[str] = set()
        self.latest: Message | None = None
        self.complete = True

    def observe(self, message: Message, pending: list[Outreach], now: datetime) -> None:
        date = message.date
        if (
            not date
            or date.utcoffset() is None
            or message.ambiguous_headers
            or not message.thread_id
            or not (message.to or message.cc or message.bcc)
        ):
            self.complete = False
            return
        self.seen.add(copy_id(message.message_id))
        if date <= now and (not self.latest or date > self.latest.date):
            self.latest = message
        for row in pending:
            # Date headers have second precision and the two clocks can disagree.
            start = row.attempts[-1].reserved_at.replace(microsecond=0) - timedelta(minutes=10)
            if date >= start and (
                (row.thread_id and thread_id(message.thread_id) == row.thread_id)
                or any(
                    _mailbox(a) == _mailbox(row.to)
                    for a in (*message.to, *message.cc, *message.bcc)
                )
            ):
                self.blocked.add(row.id)

    def close_if_absent(
        self, store: Store, journal: Receipts, mail: MailBinding, row: Outreach, now: datetime
    ) -> None:
        attempt = row.attempts[-1]
        if (
            not self.complete
            or row.id in self.blocked
            or not self.latest
            or self.latest.date <= attempt.reserved_at
            or now - attempt.reserved_at < timedelta(hours=1)
            or journal.quarantined()
        ):
            return
        snapshot = store.read()
        crm = snapshot.crm
        if (
            crm.outbox.get(row.id) != row
            or row.prospect_id not in crm.prospects
            or not crm.operations
            or crm.operations.profile.mailboxes.send != mail.sender
            or journal.get(row)
        ):
            return
        # Do not apply a new account's history to an older reservation. A direct
        # reply to the outgoing wire ID also contradicts absence, even without a copy.
        wire = copy_id(wire_id(mail.sender, row))
        configured = reserved = 0
        for entry in snapshot.ledger.values():
            command = entry.command
            payload = command.payload
            if command.type == "configure_operations":
                configured = max(configured, entry.revision)
            elif command.type == "reserve" and payload.get("attemptId") == attempt.id:
                reserved = min(reserved or entry.revision, entry.revision)
            elif command.type == "ingest_message" and (
                wire == payload.get("inReplyTo") or wire in (payload.get("references") or [])
            ):
                return
        if not 0 < configured < reserved:
            return
        # A previously observed copy missing from this scan contradicts completeness.
        start = attempt.reserved_at.replace(microsecond=0) - timedelta(minutes=10)
        if any(
            m.direction == Direction.OUTBOUND and m.at >= start and m.id not in self.seen
            for m in crm.messages.values()
        ):
            return
        command = Command(
            CommandId(f"outcome:{_key(row)}:absent"),
            "outcome",
            now,
            {
                "outreachId": row.id,
                "attemptId": attempt.id,
                "outcome": "failed",
                "sentAbsence": {
                    "account": mail.sender,
                    "laterSentId": copy_id(self.latest.message_id),
                    "scannedFrom": now.isoformat(),
                },
            },
        )
        with suppress(RevisionConflict, CommandRejected):
            store.execute(snapshot.revision, command)
