"""Close an attempt that lost its receipt from its own copy in the Sent folder."""

from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime

from sdr_core.adapters.mail.base import Message
from sdr_core.core.model import OPEN, CommandRejected, Outreach, OutreachStatus
from sdr_core.core.reservation import undisturbed
from sdr_core.core.store import RevisionConflict, Store

from .binding import MailBinding
from .mail import Receipts, copy_id, outcome, prepared, thread_id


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
    store: Store, mail: MailBinding, row: Outreach, copy: Message, now: datetime
) -> None:
    """Record the send as accepted if `copy`, the only candidate in Sent, proves it and nothing
    else happened to the prospect since the reservation. Otherwise change nothing."""
    journal = Receipts(store.directory)
    snapshot = store.read()
    row = snapshot.crm.outbox[row.id]
    if row.status not in OPEN or journal.get(row) or journal.quarantined():
        return
    try:
        parent = journal.parent(snapshot.crm, row)
        sent = prepared(mail.sender, replace(row, status=OutreachStatus.SENDING), parent)
    except ValueError:
        return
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
        return
    receipt = mail.recovered(sent, copy)
    if receipt is None or (sent.thread and receipt.thread_id != sent.thread.thread_id):
        return
    accepted = max(receipt.accepted_at.astimezone(UTC), row.attempts[-1].reserved_at)
    receipt = replace(receipt, accepted_at=accepted)
    if not undisturbed(
        snapshot.crm,
        snapshot.ledger,
        row,
        copy_id(receipt.message_id),
        thread_id(receipt.thread_id),
    ):
        return
    journal.observe(row, receipt)
    # The revision is the one just judged. A write in between, or a refusal by the CRM, leaves
    # the attempt open and must not stop the scan.
    with suppress(RevisionConflict, CommandRejected):
        store.execute(snapshot.revision, outcome(row, receipt, now))
    journal.settle(store.read().crm)
