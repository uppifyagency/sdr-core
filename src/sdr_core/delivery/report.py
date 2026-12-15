"""One private snapshot and at most one dispatch per local day under cycle.lock."""

from __future__ import annotations

import os
from enum import StrEnum
from typing import TYPE_CHECKING

from sdr_core.adapters.mail.base import MESSAGE_ID, Message, MessageId, PreparedMessage
from sdr_core.core.commands import Command
from sdr_core.core.model import CommandId, CommandRejected
from sdr_core.core.report import report, report_due, report_text
from sdr_core.core.send_policy import SendRejected, check_mailbox_fresh

from .binding import MailBinding
from .inbox import PAGE, _page
from .mail import Receipts, copy_id

if TYPE_CHECKING:
    from .cycle import Delivery


class ReportMode(StrEnum):
    LOCAL = "local"
    SEND = "send"


def _find(mail: MailBinding, request: PreparedMessage) -> Message | None:
    """Search the whole folder, including copies whose provider rewrote the wire ID."""
    proof = None
    cursor = None
    while True:
        batch = _page(mail, mail.sender, "Sent", cursor, PAGE)
        for msg in batch.messages:
            if msg.incomplete_headers:
                raise CommandRejected("incomplete Sent headers")
            if request.subject not in (
                msg.subject,
                *msg.extra_subjects,
            ) and request.message_id not in (msg.message_id, *msg.extra_message_ids):
                continue
            if (
                proof is not None
                or msg.ambiguous_headers
                or msg.extra_subjects
                or msg.extra_message_ids
                or msg.sender != (request.sender,)
                or msg.to != (request.to,)
                or msg.cc
                or msg.bcc
                or msg.subject != request.subject
                or not MESSAGE_ID.fullmatch(msg.message_id)
            ):
                raise CommandRejected("ambiguous report evidence in Sent")
            proof = msg
        if not batch.has_more:
            return proof
        cursor = batch.next_cursor


def run_report(host: Delivery) -> None:
    """Called before ordinary sync. Only a verified Sent copy closes the day."""
    mode = host.report_mode
    directory = host.store.directory
    active = directory / "active"
    if mode is None or not active.is_file():
        return
    snap = host.checked()
    profile = host.rules.profile
    now = host.clock()
    if not report_due(snap.crm, profile, now):
        return
    day = profile.calendar.local_date(now).isoformat()
    path = directory / "reports" / f"{day}.txt"
    journal = Receipts(directory)
    if not path.exists():
        path.parent.mkdir(mode=0o700, exist_ok=True)
        try:
            check_mailbox_fresh(snap.crm, snap.crm.policy, now)
            fresh = not journal.quarantined()
        except SendRejected:
            fresh = False
        text = report_text(report(snap.crm, profile, now), fresh=fresh)
        temporary = path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8", newline="") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    if mode is not ReportMode.SEND:
        return
    owner = profile.owner.email
    if profile.report.to != owner or profile.mailboxes.owner != owner:
        raise CommandRejected("report destination must be the owner")
    sender = host.mail.sender
    request = PreparedMessage(
        sender,
        owner,
        f"Daily report for {day}",
        path.read_text(encoding="utf-8"),
        MessageId(f"<report-{day}.{sender}>"),
    )
    proof = _find(host.mail, request)
    if proof is None:
        with host.store.guard(snap.revision) as current:
            host.checked(current)
            at = host.clock()
            if (
                not active.is_file()
                or host.report_mode is not ReportMode.SEND
                or profile.calendar.local_date(at).isoformat() != day
                or not report_due(current.crm, profile, at)
                or not journal.claim_report(day)
            ):
                return
            host.mail.send(request)
        proof = _find(host.mail, request)
    if proof:
        host.store.execute(
            host.checked().revision,
            Command(
                CommandId(f"report:{day}"),
                "record_report",
                now,
                {"receipt": copy_id(proof.message_id)},
            ),
        )
