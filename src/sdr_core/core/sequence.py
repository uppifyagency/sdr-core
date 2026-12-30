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

from sdr_core.core import (
    activity,
    content_policy,
    experiments,
    inbound,
    recipients,
    send_policy,
    suppression,
)
from sdr_core.core.codec import JsonObject, encode
from sdr_core.core.contact_policy import check_contact_policy
from sdr_core.core.deals import Assignee, DealStage
from sdr_core.core.model import (
    OPEN,
    Attempt,
    AttemptId,
    AttemptOutcome,
    Category,
    CommandRejected,
    CrmState,
    Direction,
    EmailAddress,
    FollowUpPause,
    FollowUpSkip,
    MessageId,
    Outreach,
    OutreachId,
    OutreachStatus,
    ProspectId,
    Receipt,
    Referral,
    Reply,
    SendingPolicy,
    SequenceClosure,
    SequenceStep,
    Stage,
    ThreadId,
)

REPLY_PREFIX = re.compile(r"(?:re|aw|sv|antw)\s*:", re.I)


class SequenceStatus(StrEnum):
    ACTIVE = "active"
    CLOSED = "closed"
    COMPLETED = "completed"
    REPLIED = "replied"
    BOUNCED = "bounced"
    OUT_OF_CRM = "out_of_crm"
    REFERRED = "referred"  # a referral born from mail on this sequence went to a colleague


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
    planned: date | None  # the date set by step 1 alone; next_due is later when a step was late
    thread_id: ThreadId | None


def _step(outreach: Outreach) -> int:
    assert isinstance(outreach.purpose, SequenceStep)
    return outreach.purpose.number


def _addresses_mailbox(to: EmailAddress, addresses: tuple[EmailAddress, ...]) -> bool:
    mailbox = suppression._mailbox(to)
    return any(suppression._mailbox(address) == mailbox for address in addresses)


def _view(crm: CrmState, policy: SendingPolicy, entries: list[Outreach]) -> SequenceView:
    to = entries[0].purpose.first_recipient or entries[0].to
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
        if closure := crm.sequence_closures.get(to):
            stops.append((closure.at, SequenceStatus.CLOSED))
        # An accepted referral passes the contact on, whatever later lifts a hold on the source.
        for item in crm.outbox.values():
            source = (
                crm.messages.get(item.purpose.message_id)
                if isinstance(item.purpose, Referral)
                else None
            )
            if (
                source is not None
                and item.receipt is not None
                and item.status == OutreachStatus.SENT
                and source.at > first_sent
                and (
                    (thread is not None and source.thread_id == thread)
                    or _addresses_mailbox(to, (source.sender,))
                )
            ):
                stops.append((item.receipt.accepted_at, SequenceStatus.REFERRED))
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
            if activity.closed_referral(crm, message):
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
    planned = next_due = None
    if status == SequenceStatus.ACTIVE and done >= 1:
        assert first is not None and first.receipt is not None and sent[-1].receipt is not None
        local_date = policy.calendar().local_date
        days = policy.step_days
        planned = local_date(first.receipt.accepted_at) + timedelta(days=days[done])
        # A late step moves the next one, so two steps are never closer than the profile says.
        gap = timedelta(days=days[done] - days[done - 1])
        next_due = max(planned, local_date(sent[-1].receipt.accepted_at) + gap)
    return SequenceView(
        prospect_id=min(entries, key=lambda o: (_step(o), o.created_at)).prospect_id,
        to=to,
        sent=sent,
        status=status,
        stopped_at=stop[0] if stop else None,
        in_flight=any(o.status in OPEN for o in entries),
        next_step=done + 1 if status == SequenceStatus.ACTIVE else None,
        next_due=next_due,
        planned=planned,
        thread_id=thread,
    )


def sequences(crm: CrmState) -> Mapping[EmailAddress, SequenceView]:
    """One view per recipient address with at least one step in the outbox."""
    if crm.policy is None:
        return {}
    grouped: dict[EmailAddress, list[Outreach]] = defaultdict(list)
    for outreach in crm.outbox.values():
        if isinstance(outreach.purpose, SequenceStep):
            grouped[outreach.purpose.first_recipient or outreach.to].append(outreach)
    return {to: _view(crm, crm.policy, entries) for to, entries in grouped.items()}


def sequence_of(crm: CrmState, to: EmailAddress) -> SequenceView | None:
    if crm.policy is None:
        return None
    entries = [
        outreach
        for outreach in crm.outbox.values()
        if isinstance(outreach.purpose, SequenceStep)
        and (outreach.purpose.first_recipient or outreach.to) == to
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
        raise CommandRejected(
            f"{to} was already contacted per sent mail: check the history", "already_contacted"
        )
    if any(
        isinstance(o.purpose, SequenceStep)
        and o.to == to
        and o.prospect_id != prospect_id
        and o.status in (OutreachStatus.SENT, *OPEN)
        for o in crm.outbox.values()
    ):
        raise CommandRejected(
            f"{to} is already in a sequence of another prospect", "other_prospect"
        )
    view = sequence_of(crm, to)
    if (
        view
        and view.in_flight
        and any(
            o.status in OPEN
            for o in crm.outbox.values()
            if isinstance(o.purpose, SequenceStep) and o.purpose.first_recipient == to
        )
    ):
        raise CommandRejected("third step is already in flight")
    if view is not None and view.status in (
        SequenceStatus.CLOSED,
        SequenceStatus.REPLIED,
        SequenceStatus.BOUNCED,
        SequenceStatus.OUT_OF_CRM,
        SequenceStatus.REFERRED,
    ):
        raise CommandRejected(
            f"sequence to {to} stopped ({view.status}) at {view.stopped_at}: "
            "write to this recipient only as a reply",
            view.status.value,
        )
    if view is not None and view.status == SequenceStatus.COMPLETED:
        raise CommandRejected(f"sequence to {to} is completed: no further step", view.status.value)
    done = _step(view.sent[-1]) if view and view.sent else 0
    if step != done + 1:
        raise CommandRejected(
            f"step {step} is out of order: the last step sent is {done}", "step_order"
        )
    if view is not None and view.planned is not None:
        _check_due(crm, step, view.planned, at)
    return view


def _check_due(crm: CrmState, step: int, due: date, at: datetime) -> None:
    if _policy(crm).calendar().local_date(at) < due:
        raise CommandRejected(f"step {step} is not due yet: due on {due}")


def _admit_spacing(crm: CrmState, to: EmailAddress, step: int, at: datetime) -> None:
    """Only new commands keep the distance from a late step. Older ledgers still replay."""
    view = sequence_of(crm, to)
    if view is not None and view.next_due is not None and view.next_step == step:
        _check_due(crm, step, view.next_due, at)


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
    labels: Mapping[str, str] = dataclasses.field(default_factory=dict)
    outside_experiment: str | None = None
    farewell: str | None = None  # the sentence of the last step that says it is the last


def _anchor(crm, payload):
    prospect = crm.prospects.get(payload.prospect_id)
    if (
        payload.step == 3
        and prospect
        and prospect.second_contact
        and prospect.second_contact.email == payload.to
    ):
        active = [
            v.to
            for v in sequences(crm).values()
            if v.prospect_id == prospect.id and v.status == SequenceStatus.ACTIVE and v.sent
        ]
        if len(active) != 1:
            raise CommandRejected("a second contact requires one active sequence")
        return active[0]
    return payload.to


def admit_step(crm: CrmState, payload: PrepareStep, at: datetime) -> None:
    content_policy.check_characters(f"{payload.subject or ''}\n{payload.body}")
    first = _anchor(crm, payload)
    if crm.policy:
        check_contact_policy(crm, payload.prospect_id, first, payload.step, at)
    _admit_spacing(crm, first, payload.step, at)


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
    first_to = _anchor(crm, payload)
    _check_contact(crm, payload.prospect_id, first_to)
    rules = activity.bound(crm)
    prospect = crm.prospects[payload.prospect_id]
    if payload.step != 1 and (payload.labels or payload.outside_experiment is not None):
        raise CommandRejected("only first steps have experiment labels")
    last_step = len(policy.step_days)
    if not 1 <= payload.step <= last_step:
        raise CommandRejected(f"step must be 1 to {last_step}, got {payload.step}")
    if not payload.body.strip():
        raise CommandRejected("body must not be blank")
    view = _check_sequence(crm, payload.prospect_id, first_to, payload.step, at)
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
    if first_to != payload.to:
        if (
            not thread
            or not payload.subject
            or not payload.subject.strip()
            or REPLY_PREFIX.match(payload.subject.strip())
        ):
            raise CommandRejected("second contact needs the original thread and a new subject")
        subject = payload.subject.strip()
        thread = None
    elif payload.step > 1:
        if thread is None or view is None:
            raise CommandRejected(f"step {payload.step} needs the step-1 thread")
        if payload.subject is not None:
            raise CommandRejected(
                f"step {payload.step} goes on the step-1 thread {thread}: leave subject out"
            )
        first = view.sent[0].subject
        # A subject stored before the encoding check must not reach the prospect again.
        content_policy.check_characters(first)
        subject = first if REPLY_PREFIX.match(first) else "Re: " + first
    elif payload.subject is None or not payload.subject.strip():
        raise CommandRejected("step 1 needs a subject")
    else:
        subject = payload.subject.strip()
    body = content_policy.render_body(rules.profile, prospect, payload.body)
    outreach = Outreach(
        id=payload.outreach_id,
        prospect_id=payload.prospect_id,
        to=payload.to,
        subject=subject,
        body=body,
        profile_digest=rules.digest,
        labels=payload.labels,
        outside_experiment=payload.outside_experiment,
        purpose=SequenceStep(payload.step, first_to if first_to != payload.to else None),
        content_hash=content_hash(payload.to, subject, body),
        created_at=at,
        thread_id=thread,
        farewell=payload.farewell if payload.step == last_step else None,
    )
    if payload.step == 1:
        outreach = experiments.label_first_step(crm, rules.profile, prospect, outreach, at)
    return _save_ready(crm, outreach, at)


def _context(crm: CrmState, pid: ProspectId, approved: str | None = None) -> str:
    """Bind the copy to the record and the particular action that prompted it."""
    prospect = crm.prospects[pid]
    record = encode(prospect)
    deal = encode(crm.deals.get(pid))

    def digest() -> str:
        return hashlib.sha256(json.dumps([record, deal], sort_keys=True).encode()).hexdigest()

    if prospect.city is None and prospect.source_key is None:
        # Some drafts were approved with both null keys. Keep that exact digest if it
        # still matches the complete record, otherwise use the original wire format.
        if approved is not None and approved == digest():
            return approved
        del record["city"], record["sourceKey"]
    return digest()


def _save_ready(crm: CrmState, outreach: Outreach, at: datetime):
    existing = crm.outbox.get(outreach.id)
    approved = existing.context_digest if existing else None
    outreach = dataclasses.replace(
        outreach, context_digest=_context(crm, outreach.prospect_id, approved)
    )
    if existing is not None:
        if existing.status != OutreachStatus.READY:
            raise CommandRejected(f"outreach {existing.id} is {existing.status}, not ready")
        if dataclasses.replace(outreach, created_at=existing.created_at) != existing:
            raise CommandRejected(f"outreach {existing.id} exists with different content")
    check_ready(crm, outreach, at)
    if existing:
        return crm, _prepared(existing)
    outbox = {**crm.outbox, outreach.id: outreach}
    return dataclasses.replace(crm, outbox=outbox), _prepared(outreach)


@dataclass(frozen=True)
class Reserve:
    outreach_id: OutreachId
    attempt_id: AttemptId
    content_hash: str


def _admit_reminder(crm: CrmState, pid: ProspectId) -> None:
    """A reminder says that nobody answered. Any open message from the company may be the answer."""
    deal = crm.deals.get(pid)
    if crm.operations is None or deal is None or deal.next_action is None:
        return
    reminder = deal.stage == DealStage.NURTURE or deal.next_action.assignee == Assignee.PROSPECT
    if (
        reminder
        and deal.stage == DealStage.OFFER
        and not activity.agent_follows_offer(deal, crm.operations.profile)
    ):
        raise CommandRejected("offer follow-ups belong to the owner", "owner")
    if reminder and any(pid in held for held in activity.index(crm, crm.operations).holds.values()):
        raise CommandRejected(
            "a message about this prospect is open: handle it before a reminder",
            "waiting_for_reply",
        )


def admit_reply(crm: CrmState, payload: "PrepareReply", at: datetime) -> None:
    content_policy.check_characters(payload.body)
    _admit_reminder(crm, payload.prospect_id)


def admit_reserve(crm: CrmState, payload: Reserve, at: datetime) -> None:
    outreach = crm.outbox.get(payload.outreach_id)
    if outreach is None:
        return
    if isinstance(outreach.purpose, SequenceStep):
        first = outreach.purpose.first_recipient or outreach.to
        check_contact_policy(crm, outreach.prospect_id, first, outreach.purpose.number, at)
        _admit_spacing(crm, first, outreach.purpose.number, at)
    elif isinstance(outreach.purpose, Reply):
        _admit_reminder(crm, outreach.prospect_id)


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
    if isinstance(outreach.purpose, SequenceStep):
        _check_contact(crm, outreach.prospect_id, outreach.purpose.first_recipient or outreach.to)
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
        if outreach.status == OutreachStatus.UNKNOWN:
            raise CommandRejected("unknown delivery: reconcile the existing attempt")
        check_ready(crm, outreach, at)
        return crm, result
    if outreach.status != OutreachStatus.READY:
        raise CommandRejected(f"outreach {outreach.id} is {outreach.status}, not ready")
    if any(o.to == outreach.to and o.status in OPEN for o in crm.outbox.values()):
        raise CommandRejected(f"another send to {outreach.to} is already in flight")
    policy = _policy(crm)
    if isinstance(outreach.purpose, SequenceStep):
        view = _check_sequence(
            crm,
            outreach.prospect_id,
            outreach.purpose.first_recipient or outreach.to,
            outreach.purpose.number,
            at,
        )
        if outreach.purpose.number > 1 and (
            not view
            or not view.thread_id
            or (not outreach.purpose.first_recipient and view.thread_id != outreach.thread_id)
        ):
            raise CommandRejected("step thread changed since prepare")
        if (outreach.purpose.number == len(policy.step_days)) != (outreach.farewell is not None):
            raise CommandRejected(
                "final step changed since prepare: prepare with the current policy"
            )
    check_ready(crm, outreach, at)
    if not isinstance(outreach.purpose, Reply):
        send_policy.check_limits(crm, policy, outreach, at)
    else:
        deal = crm.deals[outreach.prospect_id]
        reminder = deal.stage == DealStage.NURTURE or deal.next_action.assignee == Assignee.PROSPECT
        if (
            not reminder
            and crm.operations
            and not crm.operations.profile.calendar.in_reply_window(at)
        ):
            raise send_policy.SendRejected("outside the reply window")
        if reminder and not policy.calendar().in_send_window(at):
            raise send_policy.SendRejected(
                "reminder outside the send window", send_policy.next_window_open(policy, at)
            )
    send_policy.check_mailbox_fresh(crm, policy, at)
    sending = dataclasses.replace(
        outreach.advance(OutreachStatus.SENDING),
        attempts=(*outreach.attempts, Attempt(payload.attempt_id, reserved_at=at)),
    )
    return dataclasses.replace(crm, outbox={**crm.outbox, outreach.id: sending}), result


@dataclass(frozen=True)
class SentAbsence:
    """A trusted reader's attestation for a full scan of the sending account."""

    account: EmailAddress
    later_sent_id: MessageId
    scanned_from: datetime


@dataclass(frozen=True)
class RecordOutcome:
    outreach_id: OutreachId
    attempt_id: AttemptId
    outcome: AttemptOutcome
    receipt: Receipt | None = None
    sent_absence: SentAbsence | None = dataclasses.field(
        default=None, metadata={"omit_empty": True}
    )


def admit_outcome(crm: CrmState, payload: RecordOutcome, at: datetime) -> None:
    """A thread holds the mail of one prospect. A receipt that names the thread of another one
    is a mistake, and every message in that thread would then reach both."""
    outreach = crm.outbox.get(payload.outreach_id)
    thread = payload.receipt.thread_id if payload.receipt else None
    if outreach is None or thread is None:
        return
    for other in sorted(crm.outbox.values(), key=lambda o: o.id):
        if other.prospect_id != outreach.prospect_id and thread in (
            other.thread_id,
            other.receipt and other.receipt.thread_id,
        ):
            raise CommandRejected(
                f"thread {thread} already carries {other.id} to prospect {other.prospect_id}, "
                f"not to {outreach.prospect_id} of {outreach.id}: check the receipt"
            )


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
    proof = payload.sent_absence
    if proof is not None:
        witness = crm.messages.get(proof.later_sent_id)
        if (
            payload.outcome != AttemptOutcome.FAILED
            or not crm.operations
            or not witness
            or witness.direction != Direction.OUTBOUND
            or proof.account != crm.operations.profile.mailboxes.send
            or witness.sender != proof.account
            or proof.scanned_from != at
            or any(
                m.direction == Direction.OUTBOUND
                and m.at >= last.reserved_at.replace(microsecond=0) - timedelta(minutes=10)
                and (
                    (outreach.thread_id and m.thread_id == outreach.thread_id)
                    or _addresses_mailbox(outreach.to, m.to + m.cc)
                )
                for m in crm.messages.values()
            )
            or not last.reserved_at < witness.at <= at
            or at - last.reserved_at < timedelta(hours=1)
        ):
            raise CommandRejected("invalid Sent recovery evidence")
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
            dataclasses.replace(
                last,
                outcome=payload.outcome,
                outcome_at=at,
                later_sent_id=proof.later_sent_id if proof else None,
            ),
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
    state = dataclasses.replace(crm, prospects=prospects, outbox=outbox)
    return activity.settle_owner_copies(activity.after_receipt(state, updated)), result


@dataclass(frozen=True)
class CloseSequence:
    prospect_id: ProspectId
    email: EmailAddress
    reason: str


def close_sequence(
    crm: CrmState, payload: CloseSequence, at: datetime
) -> tuple[CrmState, JsonObject]:
    pid, to, reason = payload.prospect_id, payload.email, payload.reason.strip()
    if not 1 <= len(reason) <= 500:
        raise CommandRejected("closure reason needs 1 to 500 characters")
    view = sequence_of(crm, to)
    if (
        not view
        or view.prospect_id != pid
        or to in crm.sequence_closures
        or not view.thread_id
        or not view.sent
        or view.sent[-1].receipt.accepted_at > at
        or any(o.prospect_id == pid and o.status in OPEN for o in crm.outbox.values())
    ):
        raise CommandRejected("expected an active sequence with no unresolved attempts")
    closure = SequenceClosure(pid, view.thread_id, reason, at)
    state = dataclasses.replace(crm, sequence_closures={**crm.sequence_closures, to: closure})
    # A non-commercial suggestion can itself be the only stop on an active sequence.
    if view.status != SequenceStatus.ACTIVE:
        retired = tuple(
            msg.id for msg in crm.messages.values() if activity.closed_referral(state, msg)
        )
        eligible = dataclasses.replace(crm, reviewed=(*crm.reviewed, *retired))
        if sequence_of(eligible, to).status != SequenceStatus.ACTIVE:
            raise CommandRejected("expected an active sequence")
    return state, {"prospectId": pid, "email": to, "status": "closed"}


@dataclass(frozen=True)
class SkipFollowUp:
    prospect_id: ProspectId
    email: EmailAddress
    reason: str


def skip_follow_up(
    crm: CrmState, payload: SkipFollowUp, at: datetime
) -> tuple[CrmState, JsonObject]:
    pid, to, reason = payload.prospect_id, payload.email, payload.reason.strip()
    if not 1 <= len(reason) <= 500:
        raise CommandRejected("skip reason needs 1 to 500 characters")
    view = sequence_of(crm, to)
    day = _policy(crm).calendar().local_date(at)
    if (
        not view
        or view.prospect_id != pid
        or not view.next_due
        or view.next_due > day
        or not view.next_step
        or not view.thread_id
        or view.in_flight
        or any(o.to == to and o.status in OPEN for o in crm.outbox.values())
    ):
        raise CommandRejected("an active follow-up must be due")
    _check_contact(crm, pid, to)
    _check_pause(crm, view.next_step)
    rules = activity.bound(crm)
    activity.check_step(crm, rules, activity.index(crm, rules), pid, to, view.next_step, at)
    check_contact_policy(crm, pid, to, view.next_step, at)
    until = day + timedelta(days=1)
    skip = FollowUpSkip(pid, view.next_step, reason, at, until)
    updated = dataclasses.replace(crm, follow_up_skips={**crm.follow_up_skips, to: skip})
    return updated, {
        "prospectId": pid,
        "email": to,
        "step": view.next_step,
        "until": until.isoformat(),
    }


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


def check_ready(crm: CrmState, item: Outreach, at: datetime, owners=None) -> None:
    """Common admission for a new draft, repeated prepare, queue and reservation."""
    rules = activity.bound(crm)
    owners = owners or activity.index(crm, rules)
    if item.created_at > at:
        raise CommandRejected("prepared in the future")
    if item.profile_digest != rules.digest:
        raise CommandRejected("profile changed since prepare")
    if item.content_hash != content_hash(item.to, item.subject, item.body):
        raise CommandRejected("prepared content changed")
    pid = item.prospect_id
    prospect = crm.prospects[pid]
    if isinstance(item.purpose, SequenceStep):
        step = item.purpose.number
        first = item.purpose.first_recipient or item.to
        activity.check_step(crm, rules, owners, pid, first, step, at)
        target = recipients.destination(crm, rules, owners, pid, first, step, at, item.id)
        if item.to != target:
            raise CommandRejected("step recipient changed: check the queue")
        if item.purpose.first_recipient:
            active = [
                v
                for v in sequences(crm).values()
                if v.prospect_id == pid and v.sent and v.status == SequenceStatus.ACTIVE
            ]
            if len(active) != 1 or active[0].to != first or active[0].next_step != 3:
                raise CommandRejected("expected a single active third step")
        if step == 1:
            experiments.check_first_step(crm, rules.profile, prospect, item, at)
    elif isinstance(item.purpose, Referral):
        recipients.check_referral(
            crm, rules, owners, pid, item.purpose.message_id, item.to, at, item.id
        )
    else:
        msg = activity.check_reply(crm, rules, owners, pid, item.to, item.purpose.message_id, at)
        if msg.thread_id != item.thread_id or item.created_at < crm.deals[pid].at:
            raise CommandRejected("conversation changed since preparation")
    if (at - item.created_at).days > 7:
        raise CommandRejected("draft expired: review the conversation and prepare again")
    if item.context_digest != _context(crm, pid, item.context_digest):
        raise CommandRejected("prospect or next action changed since preparation")
    content_policy.check_content(rules.profile, prospect, item, tuple(crm.outbox.values()))


@dataclass(frozen=True)
class PrepareReferral:
    outreach_id: OutreachId
    prospect_id: ProspectId
    message_id: MessageId
    to: EmailAddress
    subject: str
    body: str
    citation: str


def prepare_referral(crm: CrmState, payload: PrepareReferral, at: datetime):
    rules = activity.bound(crm)
    citation = payload.citation.strip()
    subject = payload.subject.strip()
    content_policy.check_characters(subject + "\n" + payload.body)
    if not subject or REPLY_PREFIX.match(subject) or payload.prospect_id not in crm.prospects:
        raise CommandRejected("expected a known prospect and a new subject")
    body = content_policy.render_body(
        rules.profile, crm.prospects[payload.prospect_id], payload.body
    )
    item = Outreach(
        payload.outreach_id,
        payload.prospect_id,
        payload.to,
        subject,
        body,
        Referral(payload.message_id, citation),
        content_hash(payload.to, subject, body),
        at,
        profile_digest=rules.digest,
    )
    return _save_ready(crm, item, at)


@dataclass(frozen=True)
class PrepareReply:
    outreach_id: OutreachId
    prospect_id: ProspectId
    message_id: MessageId
    to: EmailAddress
    body: str


def prepare_reply(crm: CrmState, payload: PrepareReply, at: datetime):
    rules = activity.bound(crm)
    msg = activity.check_reply(
        crm,
        rules,
        activity.index(crm, rules),
        payload.prospect_id,
        payload.to,
        payload.message_id,
        at,
    )
    subject = msg.subject if REPLY_PREFIX.match(msg.subject) else "Re: " + msg.subject
    body = content_policy.render_body(
        rules.profile, crm.prospects[payload.prospect_id], payload.body
    )
    item = Outreach(
        payload.outreach_id,
        payload.prospect_id,
        payload.to,
        subject,
        body,
        Reply(msg.id),
        content_hash(payload.to, subject, body),
        at,
        thread_id=msg.thread_id,
        profile_digest=rules.digest,
    )
    return _save_ready(crm, item, at)


@dataclass(frozen=True)
class ResumeHistory:
    prospect_id: ProspectId
    message_id: MessageId
    outreach_id: OutreachId


def resume_history(crm: CrmState, payload: ResumeHistory, at: datetime):
    """Recognize a verified historical first send without creating a sendable draft."""
    rules = activity.bound(crm)
    msg = crm.messages.get(payload.message_id)
    pid = payload.prospect_id
    if (
        not msg
        or msg.direction != Direction.OUTBOUND
        or msg.sender != rules.profile.mailboxes.send
        or not msg.thread_id
        or len(msg.to) != 1
        or msg.cc
        or msg.at > at
        or msg.prospect_ids != (pid,)
        or pid in crm.deals
        or payload.outreach_id in crm.outbox
        or any(
            o.prospect_id == pid or (o.receipt and o.receipt.provider_id == msg.id)
            for o in crm.outbox.values()
        )
        or any(
            other.id != msg.id
            and other.direction == Direction.OUTBOUND
            and msg.to[0] in other.to + other.cc
            for other in crm.messages.values()
        )
    ):
        raise CommandRejected("a unique historical first send is required")
    to = msg.to[0]
    _check_contact(crm, pid, to)
    activity.check_target(crm, rules, activity.index(crm, rules), pid, to, at)
    item = Outreach(
        payload.outreach_id,
        pid,
        to,
        msg.subject,
        "",
        SequenceStep(1),
        content_hash(to, msg.subject, ""),
        msg.at,
        status=OutreachStatus.SENT,
        thread_id=msg.thread_id,
        receipt=Receipt(msg.id, msg.at, msg.thread_id),
    )
    if _view(crm, crm.policy, [item]).status != SequenceStatus.ACTIVE:
        raise CommandRejected("historical conversation has stopped")
    prospect = dataclasses.replace(crm.prospects[pid], stage=Stage.CONTACTED)
    return dataclasses.replace(
        crm, outbox={**crm.outbox, item.id: item}, prospects={**crm.prospects, pid: prospect}
    ), {"outreachId": item.id}
