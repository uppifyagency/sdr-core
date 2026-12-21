"""Read-only evidence for follow-ups already admitted by the daily queue."""

from datetime import timedelta

from sdr_core.core.codec import encode
from sdr_core.core.model import AttemptOutcome, Direction, OutreachStatus, SequenceStep
from sdr_core.core.sequence import content_hash
from sdr_core.core.store import Snapshot

from .mail import copy_id, wire_id


def follow_evidence(snap: Snapshot, row: dict) -> dict | None:
    crm = snap.crm
    if not crm.operations or row.get("step", 0) < 2:
        return None
    prospect = crm.prospects.get(row["prospectId"])
    if not prospect or not prospect.dossier:
        return None
    to = row.get("firstRecipient", row["email"])
    roots = [
        item
        for item in crm.outbox.values()
        if item.prospect_id == prospect.id
        and item.to == to
        and item.status == OutreachStatus.SENT
        and item.purpose == SequenceStep(1)
    ]
    if len(roots) != 1:
        return None
    first = roots[0]
    receipt = first.receipt
    sender = crm.operations.profile.mailboxes.send
    if (
        not receipt
        or not receipt.thread_id
        or receipt.thread_id != row["threadId"]
        or not first.attempts
        or first.attempts[-1].outcome != AttemptOutcome.SENT
        or not first.body.strip()
        or first.content_hash != content_hash(to, first.subject, first.body)
        or receipt.provider_id != copy_id(wire_id(sender, first))
    ):
        return None
    copy = crm.messages.get(receipt.provider_id)
    entry = snap.ledger.get(f"ingest:{receipt.provider_id}")
    if (
        not copy
        or copy.direction != Direction.OUTBOUND
        or copy.sender != sender
        or copy.to != (to,)
        or copy.cc
        or copy.subject != first.subject
        or (copy.thread_id and copy.thread_id != receipt.thread_id)
        or abs(copy.at - receipt.accepted_at) > timedelta(days=1)
        or not entry
        or entry.command.type != "ingest_message"
        or entry.command.payload.get("id") != copy.id
    ):
        return None
    body = entry.command.payload.get("body")
    if not isinstance(body, str) or body.replace("\r\n", "\n").rstrip("\n") != first.body.replace(
        "\r\n", "\n"
    ).rstrip("\n"):
        return None
    return {
        "dossier": encode(prospect.dossier),
        "firstSend": {
            "subject": first.subject,
            "body": first.body,
            "acceptedAt": receipt.accepted_at.isoformat(),
            "messageId": copy.id,
            "threadId": receipt.thread_id,
        },
    }
