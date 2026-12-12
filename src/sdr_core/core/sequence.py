"""Sequences: the steps to one recipient, derived from the outbox, and the send commands."""

import dataclasses
import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum

from sdr_core.core import inbound, send_policy, suppression
from sdr_core.core.codec import JsonObject
from sdr_core.core.model import (
    Attempt,
    AttemptId,
    AttemptOutcome,
    Category,
    CommandRejected,
    CrmState,
    Direction,
    EmailAddress,
    FollowUpPause,
    Outreach,
    OutreachId,
    OutreachStatus,
    ProspectId,
    Receipt,
    SendingPolicy,
    SequenceStep,
    Stage,
    ThreadId,
)

REPLY_PREFIX = re.compile(r"(?:re|aw|sv|antw)\s*:", re.I)
OPEN = (OutreachStatus.SENDING, OutreachStatus.UNKNOWN)


class SequenceStatus(StrEnum):
    ACTIVE = "active"
    COMPLETED = "completed"
    REPLIED = "replied"
    BOUNCED = "bounced"
    OUT_OF_CRM = "out_of_crm"


@dataclass(frozen=True)
class SequenceView:
    prospect_id: ProspectId
    to: EmailAddress
    sent: tuple[Outreach, ...]  # SENT steps, by step number
    status: SequenceStatus
    stopped_at: datetime | None
    in_flight: bool
    next_step: int | None
    next_due: date | None  # local date in the policy timezone
    thread_id: ThreadId | None


def _step(outreach: Outreach) -> int:
    assert isinstance(outreach.purpose, SequenceStep)
    return outreach.purpose.number


def _addresses_mailbox(to: EmailAddress, addresses: tuple[EmailAddress, ...]) -> bool:
    mailbox = suppression._mailbox(to)
    return any(suppression._mailbox(address) == mailbox for address in addresses)


def _view(crm: CrmState, policy: SendingPolicy, entries: list[Outreach]) -> SequenceView:
    to = entries[0].to
    sent = tuple(sorted((o for o in entries if o.status == OutreachStatus.SENT), key=_step))
    first = next((o for o in sent if _step(o) == 1), None)
    thread = first.thread_id if first else None
    stop: tuple[datetime, SequenceStatus] | None = None
    if first is not None and first.receipt is not None:
        first_sent = first.receipt.accepted_at
        crm_copies = {o.receipt.provider_id for o in crm.outbox.values() if o.receipt}
        stops = [
            (m.at, SequenceStatus.OUT_OF_CRM)
            for m in crm.messages.values()
            if m.direction == Direction.OUTBOUND
            and m.at > first_sent
            and _addresses_mailbox(to, m.to + m.cc)
            and m.id not in crm_copies
        ]
        soft_seen = False
        for message in sorted(crm.messages.values(), key=lambda m: (m.at, m.id)):
            if message.direction != Direction.INBOUND or message.at <= first_sent:
                continue
            classification = crm.classifications.get(message.id)
            same_thread = thread is not None and message.thread_id == thread
            if classification is None:
                # Older snapshots can contain transport facts without classifications.
                if same_thread or _addresses_mailbox(to, (message.sender,)):
                    stops.append((message.at, SequenceStatus.REPLIED))
                continue
            if classification.category.is_human:
                if not same_thread and not _addresses_mailbox(to, classification.subjects):
                    continue
                status = SequenceStatus.REPLIED
            else:
                if to not in classification.subjects:
                    continue
                status = SequenceStatus.BOUNCED
                # The full state includes later DSNs. Only the second failure for this
                # recipient can stop this sequence, even on a multi-recipient report.
                if classification.category is Category.SOFT_BOUNCE and not soft_seen:
                    soft_seen = True
                    continue
            if inbound.halts_sequence(crm, classification):
                stops.append((message.at, status))
        stop = min(stops, default=None)
    done = _step(sent[-1]) if sent else 0
    if stop is not None:
        status = stop[1]
    elif done >= len(policy.step_days):
        status = SequenceStatus.COMPLETED
    else:
        status = SequenceStatus.ACTIVE
    next_due = None
    if status == SequenceStatus.ACTIVE and done >= 1:
        assert first is not None and first.receipt is not None
        start = policy.calendar().local_date(first.receipt.accepted_at)
        next_due = start + timedelta(days=policy.step_days[done])
    return SequenceView(
        prospect_id=min(entries, key=lambda o: (_step(o), o.created_at)).prospect_id,
        to=to,
        sent=sent,
        status=status,
        stopped_at=stop[0] if stop else None,
        in_flight=any(o.status in OPEN for o in entries),
        next_step=done + 1 if status == SequenceStatus.ACTIVE else None,
        next_due=next_due,
        thread_id=thread,
    )


def sequences(crm: CrmState) -> Mapping[EmailAddress, SequenceView]:
    """One view per recipient address with at least one step in the outbox."""
    if crm.policy is None:
        return {}
    grouped: dict[EmailAddress, list[Outreach]] = defaultdict(list)
    for outreach in crm.outbox.values():
        if isinstance(outreach.purpose, SequenceStep):
            grouped[outreach.to].append(outreach)
    return {to: _view(crm, crm.policy, entries) for to, entries in grouped.items()}


def sequence_of(crm: CrmState, to: EmailAddress) -> SequenceView | None:
    if crm.policy is None:
        return None
    entries = [
        outreach
        for outreach in crm.outbox.values()
        if outreach.to == to and isinstance(outreach.purpose, SequenceStep)
    ]
    return _view(crm, crm.policy, entries) if entries else None


def _policy(crm: CrmState) -> SendingPolicy:
    if crm.policy is None:
        raise CommandRejected("sending is not configured: run configure_sending first")
    return crm.policy


def _check_pause(crm: CrmState, step: int) -> None:
    pause = crm.follow_up_pause
    if pause is not None and step > 1:
        raise CommandRejected(
            f"follow-ups paused since {pause.since.isoformat()} ({pause.reason}): "
            f"no step {step} until resume_follow_ups; step 1 and replies still go out"
        )


def _check_sequence(
    crm: CrmState, prospect_id: ProspectId, to: EmailAddress, step: int, at: datetime
) -> SequenceView | None:
    _check_pause(crm, step)
    if step == 1 and any(
        m.direction == Direction.OUTBOUND and _addresses_mailbox(to, m.to + m.cc)
        for m in crm.messages.values()
    ):
        raise CommandRejected(f"{to} was already contacted per sent mail: check the history")
    if any(
        isinstance(o.purpose, SequenceStep)
        and o.to == to
        and o.prospect_id != prospect_id
        and o.status in (OutreachStatus.SENT, *OPEN)
        for o in crm.outbox.values()
    ):
        raise CommandRejected(f"{to} is already in a sequence of another prospect")
    view = sequence_of(crm, to)
    if view is not None and view.status in (
        SequenceStatus.REPLIED,
        SequenceStatus.BOUNCED,
        SequenceStatus.OUT_OF_CRM,
    ):
        raise CommandRejected(
            f"sequence to {to} stopped ({view.status}) at {view.stopped_at}: "
            "write to this recipient only as a reply"
        )
    if view is not None and view.status == SequenceStatus.COMPLETED:
        raise CommandRejected(f"sequence to {to} is completed: no further step")
    done = _step(view.sent[-1]) if view and view.sent else 0
    if step != done + 1:
        raise CommandRejected(f"step {step} is out of order: the last step sent is {done}")
    if view is not None and view.next_due is not None:
        today = _policy(crm).calendar().local_date(at)
        if today < view.next_due:
            raise CommandRejected(f"step {step} is not due yet: due on {view.next_due}")
    return view


def _check_contact(crm: CrmState, prospect_id: ProspectId, to: EmailAddress) -> None:
    prospect = crm.prospects.get(prospect_id)
    if prospect is None:
        raise CommandRejected(f"unknown prospect {prospect_id}")
    if to not in {contact.email for contact in prospect.contacts}:
        raise CommandRejected(f"{to} is not a contact of prospect {prospect.id}")


def _check_not_suppressed(crm: CrmState, to: EmailAddress) -> None:
    reason = suppression.is_suppressed(crm, to)
    if reason is not None:
        raise CommandRejected(f"{to} is suppressed ({reason})")


def _normalized(text: str) -> str:
    return " ".join(text.split()).casefold()


def content_hash(to: EmailAddress, subject: str, body: str) -> str:
    canonical = json.dumps(
        {"to": to, "subject": subject, "body": body},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class PrepareStep:
    outreach_id: OutreachId
    prospect_id: ProspectId
    to: EmailAddress
    body: str
    step: int
    subject: str | None = None
    farewell: str | None = None  # the sentence of the last step that says it is the last


def _prepared(outreach: Outreach) -> JsonObject:
    result: JsonObject = {
        "outreachId": outreach.id,
        "contentHash": outreach.content_hash,
        "status": OutreachStatus.READY.value,
        "subject": outreach.subject,
    }
    if outreach.thread_id is not None:
        result["threadId"] = outreach.thread_id
    return result


def prepare_step(crm: CrmState, payload: PrepareStep, at: datetime) -> tuple[CrmState, JsonObject]:
    policy = _policy(crm)
    _check_not_suppressed(crm, payload.to)
    _check_contact(crm, payload.prospect_id, payload.to)
    existing = crm.outbox.get(payload.outreach_id)
    if existing is not None:
        expected_subject = (
            None if existing.thread_id is not None and payload.step > 1 else existing.subject
        )
        same = (
            existing.prospect_id == payload.prospect_id
            and existing.to == payload.to
            and isinstance(existing.purpose, SequenceStep)
            and existing.purpose.number == payload.step
            and existing.body == payload.body
            and payload.subject == expected_subject
        )
        if not same:
            raise CommandRejected(f"outreach {payload.outreach_id} exists with different content")
        if existing.status != OutreachStatus.READY:
            raise CommandRejected(f"outreach {existing.id} is {existing.status}, not ready")
        return crm, _prepared(existing)
    last_step = len(policy.step_days)
    if not 1 <= payload.step <= last_step:
        raise CommandRejected(f"step must be 1 to {last_step}, got {payload.step}")
    if not payload.body.strip():
        raise CommandRejected("body must not be blank")
    view = _check_sequence(crm, payload.prospect_id, payload.to, payload.step, at)
    if payload.step == last_step:
        farewell = payload.farewell or ""
        if not farewell.strip():
            raise CommandRejected(
                f"step {last_step} is the last email: say so in the body and repeat that "
                "sentence in farewell"
            )
        if _normalized(farewell) not in _normalized(payload.body):
            raise CommandRejected("the farewell sentence is not in the body: copy it word for word")
    thread = view.thread_id if view and payload.step > 1 else None
    if payload.step > 1:
        if thread is None or view is None:
            raise CommandRejected(f"step {payload.step} needs the step-1 thread")
        if payload.subject is not None:
            raise CommandRejected(
                f"step {payload.step} goes on the step-1 thread {thread}: leave subject out"
            )
        first = view.sent[0].subject
        subject = first if REPLY_PREFIX.match(first) else "Re: " + first
    elif payload.subject is None or not payload.subject.strip():
        raise CommandRejected("step 1 needs a subject")
    else:
        subject = payload.subject.strip()
    outreach = Outreach(
        id=payload.outreach_id,
        prospect_id=payload.prospect_id,
        to=payload.to,
        subject=subject,
        body=payload.body,
        purpose=SequenceStep(payload.step),
        content_hash=content_hash(payload.to, subject, payload.body),
        created_at=at,
        thread_id=thread,
        farewell=payload.farewell if payload.step == last_step else None,
    )
    outbox = {**crm.outbox, outreach.id: outreach}
    return dataclasses.replace(crm, outbox=outbox), _prepared(outreach)


@dataclass(frozen=True)
class Reserve:
    outreach_id: OutreachId
    attempt_id: AttemptId
    content_hash: str


def reserve(crm: CrmState, payload: Reserve, at: datetime) -> tuple[CrmState, JsonObject]:
    outreach = crm.outbox.get(payload.outreach_id)
    if outreach is None:
        raise CommandRejected(f"unknown outreach {payload.outreach_id}")
    result: JsonObject = {
        "outreachId": outreach.id,
        "attemptId": payload.attempt_id,
        "status": OutreachStatus.SENDING.value,
    }
    _check_not_suppressed(crm, outreach.to)
    _check_contact(crm, outreach.prospect_id, outreach.to)
    if payload.content_hash != outreach.content_hash:
        raise CommandRejected("content changed since prepare: prepare it again")
    if any(
        attempt.id == payload.attempt_id
        for other in crm.outbox.values()
        if other.id != outreach.id
        for attempt in other.attempts
    ):
        raise CommandRejected(f"attempt id {payload.attempt_id} is already used")
    last = outreach.attempts[-1] if outreach.attempts else None
    if last is not None and last.id == payload.attempt_id and outreach.status in OPEN:
        return crm, result
    if outreach.status != OutreachStatus.READY:
        raise CommandRejected(f"outreach {outreach.id} is {outreach.status}, not ready")
    if any(o.to == outreach.to and o.status in OPEN for o in crm.outbox.values()):
        raise CommandRejected(f"another send to {outreach.to} is already in flight")
    policy = _policy(crm)
    if isinstance(outreach.purpose, SequenceStep):
        _check_sequence(crm, outreach.prospect_id, outreach.to, outreach.purpose.number, at)
        if (outreach.purpose.number == len(policy.step_days)) != (outreach.farewell is not None):
            raise CommandRejected(
                "final step changed since prepare: prepare with the current policy"
            )
        send_policy.check_limits(crm, policy, outreach, at)
    send_policy.check_mailbox_fresh(crm, policy, at)
    sending = dataclasses.replace(
        outreach.advance(OutreachStatus.SENDING),
        attempts=(*outreach.attempts, Attempt(payload.attempt_id, reserved_at=at)),
    )
    return dataclasses.replace(crm, outbox={**crm.outbox, outreach.id: sending}), result


@dataclass(frozen=True)
class RecordOutcome:
    outreach_id: OutreachId
    attempt_id: AttemptId
    outcome: AttemptOutcome
    receipt: Receipt | None = None


def record_outcome(
    crm: CrmState, payload: RecordOutcome, at: datetime
) -> tuple[CrmState, JsonObject]:
    outreach = crm.outbox.get(payload.outreach_id)
    if outreach is None:
        raise CommandRejected(f"unknown outreach {payload.outreach_id}")
    last = outreach.attempts[-1] if outreach.attempts else None
    if last is None or last.id != payload.attempt_id:
        raise CommandRejected(
            f"attempt {payload.attempt_id} is not the open attempt of {outreach.id}"
        )
    result: JsonObject = {"outreachId": outreach.id, "status": payload.outcome.value}
    receipt = payload.receipt
    if receipt and outreach.thread_id is not None and receipt.thread_id != outreach.thread_id:
        result["offThread"] = True
    if last.outcome == payload.outcome:
        if receipt != outreach.receipt:
            raise CommandRejected(f"attempt {last.id} already recorded with a different receipt")
        return crm, result
    if outreach.status not in OPEN:
        raise CommandRejected(f"outreach {outreach.id} is {outreach.status}: no outcome expected")
    if payload.outcome == AttemptOutcome.SENT:
        if receipt is None:
            raise CommandRejected("a sent outcome needs the provider receipt")
        if any(
            o.receipt and o.receipt.provider_id == receipt.provider_id for o in crm.outbox.values()
        ):
            raise CommandRejected(f"provider id {receipt.provider_id} is already used")
        if not last.reserved_at <= receipt.accepted_at <= at:
            raise CommandRejected(
                f"receipt accepted at {receipt.accepted_at.isoformat()} is outside the attempt "
                f"({last.reserved_at.isoformat()} to {at.isoformat()})"
            )
        if outreach.thread_id is not None and receipt.thread_id is None:
            raise CommandRejected(
                f"this send goes on thread {outreach.thread_id}: the receipt needs its thread id"
            )
    elif receipt is not None:
        raise CommandRejected(f"a {payload.outcome} outcome carries no receipt")
    updated = dataclasses.replace(
        outreach.advance(OutreachStatus(payload.outcome.value)),
        attempts=(
            *outreach.attempts[:-1],
            dataclasses.replace(last, outcome=payload.outcome, outcome_at=at),
        ),
        receipt=receipt,
    )
    prospects = crm.prospects
    if receipt is not None and outreach.purpose == SequenceStep(1):
        updated = dataclasses.replace(updated, thread_id=receipt.thread_id)
        prospect = crm.prospects[outreach.prospect_id]
        if prospect.stage == Stage.TO_CONTACT:
            contacted = dataclasses.replace(prospect, stage=Stage.CONTACTED)
            prospects = {**prospects, prospect.id: contacted}
    outbox = {**crm.outbox, outreach.id: updated}
    return dataclasses.replace(crm, prospects=prospects, outbox=outbox), result


@dataclass(frozen=True)
class PauseFollowUps:
    reason: str


def pause_follow_ups(
    crm: CrmState, payload: PauseFollowUps, at: datetime
) -> tuple[CrmState, JsonObject]:
    if not payload.reason.strip():
        raise CommandRejected("a pause needs a reason")
    pause = crm.follow_up_pause or FollowUpPause(since=at, reason=payload.reason.strip())
    return dataclasses.replace(crm, follow_up_pause=pause), {
        "followUpsPaused": True,
        "since": pause.since.isoformat(),
        "reason": pause.reason,
    }


@dataclass(frozen=True)
class ResumeFollowUps:
    pass


def resume_follow_ups(
    crm: CrmState, payload: ResumeFollowUps, at: datetime
) -> tuple[CrmState, JsonObject]:
    return dataclasses.replace(crm, follow_up_pause=None), {"followUpsPaused": False}
