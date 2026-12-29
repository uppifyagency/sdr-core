"""One private snapshot and at most one dispatch per local day under cycle.lock."""

from __future__ import annotations

import json
import os
from enum import StrEnum
from pathlib import Path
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


def _write(path: Path, text: str) -> None:
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8", newline="") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def _confirm_notes(host: Delivery, day: str, listed: Path) -> None:
    """Once the day's report is recorded, the notes it listed reached the owner."""
    snap = host.checked()
    recorded = snap.ledger.get(CommandId(f"report:{day}"))
    key = CommandId(f"notes:{day}")
    if not recorded or key in snap.ledger or not listed.is_file():
        return
    ids = json.loads(listed.read_text(encoding="utf-8"))
    if ids:
        payload = {"messageIds": ids, "receipt": recorded.result["receipt"]}
        host.store.execute(snap.revision, Command(key, "confirm_notes", host.clock(), payload))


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
    day = profile.calendar.local_date(now).isoformat()
    path = directory / "reports" / f"{day}.txt"
    listed = path.with_suffix(".notes.json")
    _confirm_notes(host, day, listed)
    if not report_due(snap.crm, profile, now):
        return
    journal = Receipts(directory)
    if not path.exists():
        path.parent.mkdir(mode=0o700, exist_ok=True)
        try:
            check_mailbox_fresh(snap.crm, snap.crm.policy, now)
            fresh = not journal.quarantined()
        except SendRejected:
            fresh = False
        data = report(snap.crm, profile, now)
        notes = [row["messageId"] for row in data.get("ownerNotes", {}).get("toConfirm", [])]
        # The text is the commit point: the notes it lists are always saved before it.
        _write(listed, json.dumps(notes))
        _write(path, report_text(data, fresh=fresh))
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
        _confirm_notes(host, day, listed)
