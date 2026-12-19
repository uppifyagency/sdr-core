import dataclasses
import hashlib
import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from samples import research

from sdr_core.core import sequence, suppression
from sdr_core.core.codec import encode
from sdr_core.core.commands import Command, CommandRejected, apply, rebuild
from sdr_core.core.model import (
    CrmState,
    Direction,
    EmailAddress,
    Message,
    MessageId,
    SendingPolicy,
    SourceKey,
    Stage,
    ThreadId,
)
from sdr_core.core.operations_profile import OperationsProfile, _digest
from sdr_core.core.sequence import SequenceStatus, sequence_of

EXAMPLE = Path(__file__).resolve().parent.parent / "profiles/corvino-labs"
RULES = OperationsProfile.load(EXAMPLE)
POLICY = SendingPolicy.from_profile(RULES.profile)
LABELS = {"opening": "fact", "subject": "detail", "closing": "permission"}
CHOICES = dict(rooms="seen", need="uncovered", timing="now", budget="hint", access="decision_maker")
ROME = ZoneInfo("Europe/Rome")
FAREWELL = "This is my last email on the subject."


def local(when: str) -> datetime:
    return datetime.fromisoformat(when).replace(tzinfo=ROME)


def rules_for(policy: SendingPolicy) -> OperationsProfile:
    if policy == POLICY:
        return RULES
    data = json.loads(RULES.document)
    profile = data["profile"]
    profile["caps"].update(
        daily_ramp=policy.daily_ramp,
        per_domain_daily=policy.per_domain_daily,
        shared_domains=policy.shared_domains,
    )
    profile["burst"]["limit"] = policy.burst_limit
    profile["sequence"]["step_days"] = policy.step_days
    document = json.dumps(data)
    rules = OperationsProfile(RULES.version, document, _digest(RULES.version, document))
    assert SendingPolicy.from_profile(rules.profile) == policy
    return rules


class Flow:
    """Applies real commands one after the other; `when` is a local time in Europe/Rome."""

    def __init__(self, policy: SendingPolicy = POLICY) -> None:
        self.crm, self.ledger, self.revision = CrmState(), {}, 0
        self.run("configure_operations", encode(rules_for(policy)), "2027-01-04 08:00")

    def run(self, type, payload, when, command_id=None):
        self.revision += 1
        command = Command.parse(
            {
                "commandId": command_id or f"c{self.revision}",
                "type": type,
                "at": local(when).isoformat(),
                "payload": payload,
            }
        )
        applied = apply(self.crm, self.ledger, command, self.revision)
        self.crm, self.ledger = applied.crm, applied.ledger
        return applied.result

    def prospect(self, email, when="2027-01-04 08:00"):
        payload = {
            "name": "Acme",
            "contacts": [{"email": email}],
            "country": "IT",
            "segment": "restaurants",
        }
        return self.run("add_prospect", payload, when)["prospectId"]

    def research(self, prospect_id, when):
        self.run(
            "record_dossier",
            dict(prospectId=prospect_id, research=encode(research()), choices=CHOICES),
            when,
        )

    def sync(self, when):
        self.run("record_mailbox_sync", {"syncedAt": local(when).isoformat()}, when)

    def prepare(self, outreach_id, prospect_id, to, step, when, **extra):
        payload = {
            "outreachId": outreach_id,
            "prospectId": prospect_id,
            "to": to,
            "step": step,
            "body": extra.pop("body", FAREWELL if step == 3 else f"Room {prospect_id} for {to}."),
        }
        if step == 1:
            if not self.crm.prospects[prospect_id].dossier:
                self.research(prospect_id, when)
            payload["subject"] = "Dining room"
            payload["labels"] = LABELS
        if step == len(POLICY.step_days):
            payload["farewell"] = FAREWELL
        return self.run("prepare_step", payload | extra, when)

    def reserve(self, outreach_id, when, attempt_id=None, command_id=None):
        payload = {
            "outreachId": outreach_id,
            "attemptId": attempt_id or f"A-{outreach_id}",
            "contentHash": self.crm.outbox[outreach_id].content_hash,
        }
        return self.run("reserve", payload, when, command_id)

    def outcome(self, outreach_id, outcome, when, receipt=None):
        payload = {
            "outreachId": outreach_id,
            "attemptId": self.crm.outbox[outreach_id].attempts[-1].id,
            "outcome": outcome,
        }
        if receipt is not None:
            payload["receipt"] = receipt
        return self.run("outcome", payload, when)

    def send(self, outreach_id, prospect_id, to, step, when, **extra):
        self.prepare(outreach_id, prospect_id, to, step, when, **extra)
        self.sync(when)
        self.reserve(outreach_id, when)
        receipt = {"providerId": f"G-{outreach_id}", "acceptedAt": local(when).isoformat()}
        if step == 1:
            receipt["threadId"] = f"T-{outreach_id}"
        elif self.crm.outbox[outreach_id].thread_id is not None:
            receipt["threadId"] = self.crm.outbox[outreach_id].thread_id
        return self.outcome(outreach_id, "sent", when, receipt)

    def message(self, message_id, direction, sender, to, when, thread_id=None):
        message = Message(
            id=MessageId(message_id),
            direction=direction,
            sender=EmailAddress(sender),
            to=(EmailAddress(to),),
            subject="Re: Dining room",
            at=local(when),
            thread_id=ThreadId(thread_id) if thread_id else None,
        )
        messages = {**self.crm.messages, message.id: message}
        self.crm = dataclasses.replace(self.crm, messages=messages)


BUYER = "buyer@acme.example"
AGENT = RULES.profile.mailboxes.send


@pytest.fixture
def flow():
    flow = Flow()
    flow.buyer = flow.prospect(BUYER)
    flow.send("O-1", flow.buyer, BUYER, 1, "2027-02-01 10:00")
    return flow


def test_sent_step_one_contacts_the_prospect_and_schedules_step_two(flow):
    view = sequence_of(flow.crm, EmailAddress(BUYER))
    assert flow.crm.prospects[flow.buyer].stage == Stage.CONTACTED
    assert view.status == SequenceStatus.ACTIVE
    assert (view.next_step, view.next_due) == (2, date(2027, 2, 5))
    assert view.thread_id == "T-O-1"
    assert flow.crm.outbox["O-1"].receipt.provider_id == "G-O-1"


def test_step_two_before_its_due_day_is_rejected_and_passes_on_the_due_day(flow):
    with pytest.raises(CommandRejected, match="step 2 is not due yet: due on 2027-02-05"):
        flow.prepare("O-2", flow.buyer, BUYER, 2, "2027-02-04 18:00")
    flow.prepare("O-2", flow.buyer, BUYER, 2, "2027-02-05 09:00")
    flow.sync("2027-02-04 18:00")
    with pytest.raises(CommandRejected, match="due on 2027-02-05"):
        flow.reserve("O-2", "2027-02-04 18:00")
    flow.sync("2027-02-05 09:00")
    assert flow.reserve("O-2", "2027-02-05 09:00")["status"] == "sending"


def test_step_two_goes_on_the_step_one_thread_with_a_reply_subject(flow):
    with pytest.raises(CommandRejected, match="leave subject out"):
        flow.prepare("O-2", flow.buyer, BUYER, 2, "2027-02-05 10:00", subject="New")
    result = flow.prepare("O-2", flow.buyer, BUYER, 2, "2027-02-05 10:00")
    assert result["subject"] == "Re: Dining room"
    assert result["threadId"] == "T-O-1"


def test_a_late_step_two_moves_step_three_and_keeps_the_days_between_them(flow):
    flow.send("O-2", flow.buyer, BUYER, 2, "2027-02-11 10:00")
    assert sequence_of(flow.crm, EmailAddress(BUYER)).next_due == date(2027, 2, 18)
    with pytest.raises(CommandRejected, match="step 3 is not due yet: due on 2027-02-18"):
        flow.prepare("O-3", flow.buyer, BUYER, 3, "2027-02-12 09:00")
    third = flow.prepare("O-3", flow.buyer, BUYER, 3, "2027-02-18 09:00")
    assert third["threadId"] == "T-O-1"
    flow.sync("2027-02-17 09:00")
    with pytest.raises(CommandRejected, match="due on 2027-02-18"):
        flow.reserve("O-3", "2027-02-17 09:00")


def test_a_ledger_with_steps_sent_closer_together_still_replays(flow, monkeypatch):
    flow.send("O-2", flow.buyer, BUYER, 2, "2027-02-11 10:00")
    # As before the rule: the date of step 1 alone decided.
    monkeypatch.setattr(sequence, "_admit_spacing", lambda *_: None)
    flow.send("O-3", flow.buyer, BUYER, 3, "2027-02-12 10:00")
    monkeypatch.undo()
    assert rebuild(flow.ledger.values()) == flow.crm


def test_receipt_must_be_unique_and_an_off_thread_send_remains_recorded(flow):
    when = "2027-02-05 10:00"
    flow.prepare("O-2", flow.buyer, BUYER, 2, when)
    flow.sync(when)
    flow.reserve("O-2", when)
    receipt = {"providerId": "G-O-2", "threadId": "T-other", "acceptedAt": local(when).isoformat()}
    with pytest.raises(CommandRejected, match="provider id G-O-1 is already used"):
        flow.outcome("O-2", "sent", when, receipt | {"providerId": "G-O-1"})
    result = flow.outcome("O-2", "sent", when, receipt)
    assert result == {"outreachId": "O-2", "status": "sent", "offThread": True}
    assert flow.crm.outbox["O-2"].receipt.thread_id == "T-other"
    assert flow.outcome("O-2", "sent", when, receipt) == result
    with pytest.raises(CommandRejected, match="different receipt"):
        flow.outcome("O-2", "sent", when, receipt | {"threadId": "T-O-1"})
    assert rebuild(flow.ledger.values()) == flow.crm


def test_prepare_is_idempotent_on_the_outreach_id(flow):
    first = flow.prepare("O-2", flow.buyer, BUYER, 2, "2027-02-05 10:00")
    assert flow.prepare("O-2", flow.buyer, BUYER, 2, "2027-02-05 11:00") == first
    with pytest.raises(CommandRejected, match="different content"):
        flow.prepare("O-2", flow.buyer, BUYER, 2, "2027-02-05 11:00", body="Other body")


@pytest.mark.parametrize("with_null_keys", [False, True])
def test_ready_draft_keeps_its_approved_context_across_prospect_formats(flow, with_null_keys):
    when = "2027-02-05 10:00"
    pid = flow.buyer
    flow.sync(when)
    first = flow.prepare("O-2", pid, BUYER, 2, when)
    record = encode(flow.crm.prospects[pid])
    if not with_null_keys:
        del record["city"], record["sourceKey"]
    data = json.dumps([record, encode(flow.crm.deals.get(pid))], sort_keys=True)
    approved = hashlib.sha256(data.encode()).hexdigest()
    item = flow.crm.outbox["O-2"]
    if with_null_keys:
        item = dataclasses.replace(item, context_digest=approved)
        flow.crm = dataclasses.replace(flow.crm, outbox={**flow.crm.outbox, item.id: item})
    assert item.context_digest == approved
    assert flow.prepare("O-2", pid, BUYER, 2, when) == first
    assert flow.reserve("O-2", when)["status"] == "sending"
    assert flow.crm.outbox["O-2"].context_digest == approved


@pytest.mark.parametrize(
    "field, before, after",
    [
        ("city", None, "Rome"),
        ("city", "Rome", "Paris"),
        ("source_key", None, SourceKey("source-1")),
        ("source_key", SourceKey("source-1"), SourceKey("source-2")),
    ],
)
def test_new_source_details_invalidate_a_ready_draft(flow, field, before, after):
    when = "2027-02-05 10:00"
    pid = flow.buyer
    initial = dataclasses.replace(flow.crm.prospects[pid], **{field: before})
    flow.crm = dataclasses.replace(flow.crm, prospects={pid: initial})
    flow.sync(when)
    flow.prepare("O-2", pid, BUYER, 2, when)
    changed = dataclasses.replace(initial, **{field: after})
    flow.crm = dataclasses.replace(flow.crm, prospects={pid: changed})
    with pytest.raises(CommandRejected, match="changed since preparation"):
        flow.reserve("O-2", when)


def test_a_reply_stops_the_sequence(flow):
    flow.message("M-1", Direction.INBOUND, BUYER, AGENT, "2027-02-02 08:00")
    view = sequence_of(flow.crm, EmailAddress(BUYER))
    assert view.status == SequenceStatus.REPLIED
    assert view.stopped_at == local("2027-02-02 08:00")
    with pytest.raises(CommandRejected, match=r"stopped \(replied\)"):
        flow.prepare("O-2", flow.buyer, BUYER, 2, "2027-02-05 10:00")


def test_mail_sent_outside_the_crm_stops_the_sequence_but_its_own_copy_does_not(flow):
    flow.prepare("O-2", flow.buyer, BUYER, 2, "2027-02-05 10:00")
    flow.message("G-O-1", Direction.OUTBOUND, AGENT, BUYER, "2027-02-01 10:01", "T-O-1")
    flow.message("M-early", Direction.OUTBOUND, AGENT, BUYER, "2027-01-20 10:00")
    assert sequence_of(flow.crm, EmailAddress(BUYER)).status == SequenceStatus.ACTIVE
    flow.message("M-2", Direction.OUTBOUND, AGENT, BUYER, "2027-02-03 12:00")
    view = sequence_of(flow.crm, EmailAddress(BUYER))
    assert view.status == SequenceStatus.OUT_OF_CRM
    assert view.next_step is None
    with pytest.raises(CommandRejected, match=r"stopped \(out_of_crm\)"):
        flow.prepare("O-3", flow.buyer, BUYER, 2, "2027-02-05 10:00")
    flow.sync("2027-02-05 10:00")
    with pytest.raises(CommandRejected, match=r"stopped \(out_of_crm\)"):
        flow.reserve("O-2", "2027-02-05 10:00")


def test_step_one_is_rejected_when_sent_mail_already_reached_the_recipient():
    flow = Flow()
    prospect = flow.prospect(BUYER)
    flow.message("M-1", Direction.OUTBOUND, AGENT, BUYER, "2027-01-20 10:00")
    with pytest.raises(CommandRejected, match="already contacted per sent mail"):
        flow.prepare("O-1", prospect, BUYER, 1, "2027-02-01 10:00")


def test_pause_blocks_follow_ups_but_not_step_one_until_resumed(flow):
    paused = flow.run("pause_follow_ups", {"reason": "holiday season"}, "2027-02-02 10:00")
    again = flow.run("pause_follow_ups", {"reason": "other"}, "2027-02-03 10:00")
    assert (
        again
        == paused
        == {
            "followUpsPaused": True,
            "since": local("2027-02-02 10:00").isoformat(),
            "reason": "holiday season",
        }
    )
    with pytest.raises(CommandRejected, match=r"follow-ups paused since .*\(holiday season\)"):
        flow.prepare("O-2", flow.buyer, BUYER, 2, "2027-02-05 10:00")
    other = flow.prospect("ops@beta.example")
    flow.send("O-9", other, "ops@beta.example", 1, "2027-02-05 10:00")
    assert flow.run("resume_follow_ups", {}, "2027-02-05 10:00") == {"followUpsPaused": False}
    flow.send("O-2", flow.buyer, BUYER, 2, "2027-02-05 10:30")
    flow.run("pause_follow_ups", {"reason": "review"}, "2027-02-06 10:00")
    with pytest.raises(CommandRejected, match="follow-ups paused"):
        flow.prepare("O-3", flow.buyer, BUYER, 3, "2027-02-12 10:00")


def test_last_step_needs_a_farewell_that_is_in_the_body(flow):
    flow.send("O-2", flow.buyer, BUYER, 2, "2027-02-05 10:00")
    with pytest.raises(CommandRejected, match="repeat that sentence in farewell"):
        flow.prepare("O-3", flow.buyer, BUYER, 3, "2027-02-12 10:00", farewell=" ")
    with pytest.raises(CommandRejected, match="farewell sentence is not in the body"):
        flow.prepare("O-3", flow.buyer, BUYER, 3, "2027-02-12 10:00", body="No goodbye here.")
    flow.prepare("O-3", flow.buyer, BUYER, 3, "2027-02-12 10:00", farewell=FAREWELL.upper())
    flow.sync("2027-02-12 10:00")
    flow.reserve("O-3", "2027-02-12 10:00")
    receipt = {"providerId": "G-O-3", "acceptedAt": local("2027-02-12 10:00").isoformat()}
    with pytest.raises(CommandRejected, match="receipt needs its thread id"):
        flow.outcome("O-3", "sent", "2027-02-12 10:01", receipt)
    flow.outcome("O-3", "sent", "2027-02-12 10:01", receipt | {"threadId": "T-O-1"})
    view = sequence_of(flow.crm, EmailAddress(BUYER))
    assert view.status == SequenceStatus.COMPLETED
    with pytest.raises(CommandRejected, match="completed"):
        flow.prepare("O-4", flow.buyer, BUYER, 3, "2027-02-20 10:00")


def test_outcome_checks_the_receipt_and_repeats_without_change():
    flow = Flow()
    prospect = flow.prospect(BUYER)
    flow.prepare("O-1", prospect, BUYER, 1, "2027-02-01 10:00")
    flow.sync("2027-02-01 10:00")
    flow.reserve("O-1", "2027-02-01 10:00")
    early = {"providerId": "G-1", "acceptedAt": local("2027-02-01 09:59").isoformat()}
    with pytest.raises(CommandRejected, match="outside the attempt"):
        flow.outcome("O-1", "sent", "2027-02-01 10:05", early)
    with pytest.raises(CommandRejected, match="needs the provider receipt"):
        flow.outcome("O-1", "sent", "2027-02-01 10:05")
    with pytest.raises(CommandRejected, match="carries no receipt"):
        flow.outcome("O-1", "unknown", "2027-02-01 10:05", early)
    assert flow.outcome("O-1", "unknown", "2027-02-01 10:05")["status"] == "unknown"
    before = flow.crm
    assert flow.outcome("O-1", "unknown", "2027-02-01 10:06")["status"] == "unknown"
    assert flow.crm == before
    receipt = {"providerId": "G-1", "acceptedAt": local("2027-02-01 10:02").isoformat()}
    assert flow.outcome("O-1", "sent", "2027-02-01 10:07", receipt)["status"] == "sent"
    assert flow.crm.outbox["O-1"].thread_id is None
    for subject in (None, "Follow-up"):
        with pytest.raises(CommandRejected, match="step 2 needs the step-1 thread"):
            flow.prepare("O-2", prospect, BUYER, 2, "2027-02-05 10:00", subject=subject)


def test_a_suppressed_recipient_cannot_be_reserved(monkeypatch):
    flow = Flow()
    prospect = flow.prospect(BUYER)
    flow.prepare("O-1", prospect, BUYER, 1, "2027-02-01 10:00")
    flow.sync("2027-02-01 10:00")
    monkeypatch.setattr(
        suppression, "is_suppressed", lambda crm, to: suppression.SuppressionReason.OPT_OUT
    )
    with pytest.raises(CommandRejected, match=r"suppressed \(opt_out\)"):
        flow.reserve("O-1", "2027-02-01 10:00")


def test_rebuild_from_the_ledger_matches_the_state_after_a_full_sequence(flow):
    flow.send("O-2", flow.buyer, BUYER, 2, "2027-02-05 10:00")
    flow.run("pause_follow_ups", {"reason": "review"}, "2027-02-06 10:00")
    flow.run("resume_follow_ups", {}, "2027-02-07 10:00")
    flow.send("O-3", flow.buyer, BUYER, 3, "2027-02-12 10:00")
    assert sequence_of(flow.crm, EmailAddress(BUYER)).status == SequenceStatus.COMPLETED
    assert rebuild(flow.ledger.values()) == flow.crm


def test_shorter_sequence_cannot_send_a_prepared_step_without_a_farewell(flow):
    when = "2027-02-05 10:00"
    flow.prepare("O-2", flow.buyer, BUYER, 2, when)
    shorter = rules_for(dataclasses.replace(POLICY, step_days=(0, 4)))
    flow.run("configure_operations", encode(shorter), when)
    assert flow.crm.outbox["O-2"].status == "stopped"
    flow.sync(when)
    with pytest.raises(CommandRejected, match="stopped"):
        flow.reserve("O-2", when)


def test_new_prepare_checks_suppression_even_with_an_existing_outreach_id(monkeypatch):
    flow = Flow()
    prospect = flow.prospect(BUYER)
    when = "2027-02-01 10:00"
    result = flow.prepare("O-1", prospect, BUYER, 1, when)
    original = list(flow.ledger.values())[-1].command
    monkeypatch.setattr(
        suppression, "is_suppressed", lambda crm, to: suppression.SuppressionReason.OPT_OUT
    )
    replay = apply(flow.crm, flow.ledger, original, flow.revision + 1)
    assert replay.replayed and replay.result == result
    with pytest.raises(CommandRejected, match="suppressed"):
        flow.prepare("O-1", prospect, BUYER, 1, when)
