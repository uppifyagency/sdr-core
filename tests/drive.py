"""Drives the CRM the way a caller does: commands through commands.apply, reads from the state."""

import dataclasses
from datetime import UTC, datetime, timedelta

from sdr_core.core.commands import Command, apply, rebuild
from sdr_core.core.model import (
    CrmState,
    EmailAddress,
    Outreach,
    OutreachId,
    OutreachStatus,
    ProspectId,
    Purpose,
    SequenceStep,
    ThreadId,
)

START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
AGENT = "agent@seller.test"
STEP = SequenceStep(1)


class Crm:
    def __init__(self) -> None:
        self.state = CrmState()
        self.ledger = {}
        self.clock = START
        self.seeded = False

    def run(self, kind, payload, at=None, command_id=None):
        self.clock = at or self.clock + timedelta(minutes=1)
        revision = len(self.ledger) + 1
        command = Command.parse(
            {
                "commandId": command_id or f"c{revision}",
                "type": kind,
                "at": self.clock.isoformat(),
                "payload": payload,
            }
        )
        applied = apply(self.state, self.ledger, command, revision)
        self.state, self.ledger = applied.crm, applied.ledger
        return applied.result

    def prospect(self, *emails, name="Acme"):
        result = self.run(
            "add_prospect", {"name": name, "contacts": [{"email": email} for email in emails]}
        )
        return ProspectId(result["prospectId"])

    def outreach(self, key, prospect_id, to, purpose: Purpose = STEP, thread=None):
        """No command prepares outreach yet (PR 6), so tests place it in the outbox directly."""
        self.seeded = True
        entry = Outreach(
            id=OutreachId(key),
            prospect_id=prospect_id,
            to=EmailAddress(to),
            subject="Hello",
            body="Body",
            purpose=purpose,
            content_hash="hash",
            created_at=self.clock,
            thread_id=ThreadId(thread) if thread else None,
        )
        self.state = dataclasses.replace(self.state, outbox={**self.state.outbox, entry.id: entry})

    def status(self, key) -> OutreachStatus:
        return self.state.outbox[OutreachId(key)].status

    def suppress(self, address, reason, evidence="Owner note."):
        return self.run(
            "suppress_recipient", {"address": address, "reason": reason, "evidence": evidence}
        )

    def release(self, address, evidence="Owner spoke to them.", message_id=None):
        payload = {"address": address, "evidence": evidence, "messageId": message_id}
        return self.run("release_recipient", payload)

    def ingest(
        self,
        key,
        body,
        sender="buyer@acme.example",
        subject="Re: proposal",
        at=None,
        in_reply_to="<original@seller.test>",
        **fields,
    ):
        message_at = at or self.clock + timedelta(minutes=1)
        payload = {
            "id": key,
            "direction": "inbound",
            "sender": sender,
            "to": [AGENT],
            "subject": subject,
            "at": message_at.isoformat(),
            "body": body,
            "inReplyTo": in_reply_to,
        } | fields
        return self.run("ingest_message", payload, at=max(message_at, self.clock))

    def rebuilds(self) -> bool:
        assert not self.seeded, "rebuild cannot see outreach placed by hand"
        return rebuild(self.ledger.values()) == self.state
