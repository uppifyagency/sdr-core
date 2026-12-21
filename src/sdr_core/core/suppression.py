"""Suppression list and erasure tasks: who must never get mail again, and why."""

import dataclasses
import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from sdr_core.core.codec import JsonObject
from sdr_core.core.model import (
    Category,
    CommandRejected,
    CrmState,
    Direction,
    EmailAddress,
    ErasureTask,
    ErasureTaskId,
    MessageId,
    Outreach,
    OutreachStatus,
    ProspectId,
    Referral,
    Suppression,
    SuppressionReason,
)


def _mailbox(address: EmailAddress) -> str:
    """The address without its +tag: name+tag@domain and name@domain reach the same person."""
    local, _, domain = address.rpartition("@")
    return local.split("+", 1)[0] + "@" + domain


def is_suppressed(state: CrmState, address: EmailAddress) -> SuppressionReason | None:
    """The strongest block on this address or on any +tag variant of it; other mailboxes of the
    same domain stay reachable."""
    reasons = [
        block.reason
        for block in state.suppressions.values()
        if _mailbox(block.address) == _mailbox(address)
    ]
    return max(reasons, key=lambda reason: reason.rank, default=None)


def stop_ready(state: CrmState, should_stop: Callable[[Outreach], bool]) -> CrmState:
    stopped = {
        key: outreach.advance(OutreachStatus.STOPPED)
        for key, outreach in state.outbox.items()
        if outreach.status is OutreachStatus.READY and should_stop(outreach)
    }
    return dataclasses.replace(state, outbox={**state.outbox, **stopped}) if stopped else state


def suppress(
    state: CrmState,
    address: EmailAddress,
    reason: SuppressionReason,
    evidence: str,
    at: datetime,
    message_id: MessageId | None = None,
) -> CrmState:
    """Block an address. A block never steps down; every READY outreach to a blocked address
    stops."""
    current = state.suppressions.get(address)
    if current is not None:
        at = max(at, current.at)
    if current is None or reason.rank >= current.reason.rank:
        block = Suppression(address, reason, evidence, at, message_id)
        state = dataclasses.replace(state, suppressions={**state.suppressions, address: block})
    blocked = state
    return stop_ready(blocked, lambda outreach: is_suppressed(blocked, outreach.to) is not None)


def prospects_of(state: CrmState, address: EmailAddress) -> set[ProspectId]:
    return {
        prospect.id
        for prospect in state.prospects.values()
        if any(_mailbox(contact.email) == _mailbox(address) for contact in prospect.contacts)
        or (
            prospect.second_contact and _mailbox(prospect.second_contact.email) == _mailbox(address)
        )
    } | {
        o.prospect_id
        for o in state.outbox.values()
        if isinstance(o.purpose, Referral)
        and (o.status in (OutreachStatus.SENDING, OutreachStatus.UNKNOWN) or o.receipt)
        and _mailbox(o.to) == _mailbox(address)
    }


def open_erasure_task(
    state: CrmState,
    address: EmailAddress,
    prospect_ids: set[ProspectId],
    request: str,
    at: datetime,
    message_id: MessageId | None,
) -> tuple[CrmState, ErasureTaskId]:
    """One task per message. Manual requests use the next permanent task ordinal.
    A command replay never reaches the handler, and closed tasks remain in the ledger."""
    source = f"mail:{message_id}" if message_id else f"manual:{len(state.erasure_tasks)}"
    digest = hashlib.sha256(f"{address}|{source}".encode()).hexdigest()[:12].upper()
    task_id = ErasureTaskId("E-" + digest)
    if task_id in state.erasure_tasks:
        return state, task_id
    task = ErasureTask(task_id, address, tuple(sorted(prospect_ids)), request, at, message_id)
    return dataclasses.replace(state, erasure_tasks={**state.erasure_tasks, task_id: task}), task_id


def _required(text: str, label: str) -> str:
    if not text.strip():
        raise CommandRejected(f"{label} must not be blank")
    return text.strip()


@dataclass(frozen=True)
class SuppressRecipient:
    address: EmailAddress
    reason: SuppressionReason
    evidence: str


def suppress_recipient(
    crm: CrmState, payload: SuppressRecipient, at: datetime
) -> tuple[CrmState, JsonObject]:
    evidence = _required(payload.evidence, "evidence")
    crm = suppress(crm, payload.address, payload.reason, evidence, at)
    return crm, {
        "address": payload.address,
        "reason": crm.suppressions[payload.address].reason.value,
    }


@dataclass(frozen=True)
class RecordErasureRequest:
    address: EmailAddress
    request: str
    evidence: str
    message_id: MessageId | None = None


def record_erasure_request(
    crm: CrmState, payload: RecordErasureRequest, at: datetime
) -> tuple[CrmState, JsonObject]:
    """The owner records an erasure asked by phone or found by rereading a message. The message
    need not be ingested: refusing the record would leave the address reachable."""
    request = _required(payload.request, "request")
    evidence = _required(payload.evidence, "evidence")
    crm = suppress(
        crm, payload.address, SuppressionReason.OPT_OUT, evidence, at, payload.message_id
    )
    message = crm.messages.get(payload.message_id) if payload.message_id else None
    linked = prospects_of(crm, payload.address) | set(message.prospect_ids if message else ())
    crm, task_id = open_erasure_task(
        crm,
        payload.address,
        linked,
        request,
        at,
        payload.message_id,
    )
    return crm, {
        "taskId": task_id,
        "address": payload.address,
        "reason": crm.suppressions[payload.address].reason.value,
    }


@dataclass(frozen=True)
class CloseErasureTask:
    task_id: ErasureTaskId
    outcome: str


def close_erasure_task(
    crm: CrmState, payload: CloseErasureTask, at: datetime
) -> tuple[CrmState, JsonObject]:
    """Closing records what the owner did. The suppression stays."""
    task = crm.erasure_tasks.get(payload.task_id)
    if task is None:
        raise CommandRejected(f"no erasure task {payload.task_id}")
    if task.closed_at is not None:
        raise CommandRejected(f"erasure task {task.id} was already closed at {task.closed_at}")
    closed = dataclasses.replace(task, closed_at=at, outcome=_required(payload.outcome, "outcome"))
    tasks = {**crm.erasure_tasks, task.id: closed}
    return dataclasses.replace(crm, erasure_tasks=tasks), {"taskId": task.id, "closed": True}


@dataclass(frozen=True)
class ReleaseRecipient:
    address: EmailAddress
    evidence: str
    message_id: MessageId | None = None


def release_recipient(
    crm: CrmState, payload: ReleaseRecipient, at: datetime
) -> tuple[CrmState, JsonObject]:
    address = payload.address
    block = crm.suppressions.get(address)
    if block is None:
        variant = is_suppressed(crm, address)
        raise CommandRejected(
            f"{address} has no suppression of its own"
            + (f"; a +tag variant of it is blocked ({variant})" if variant else "")
        )
    evidence = _required(payload.evidence, "evidence")
    match block.reason:
        case SuppressionReason.HARD_BOUNCE:
            raise CommandRejected(f"{address} bounced permanently; a hard bounce is never released")
        case SuppressionReason.OPT_OUT:
            _check_second_thoughts(crm, block, payload.message_id)
        case SuppressionReason.REFUSAL:
            pass
    suppressions = {key: value for key, value in crm.suppressions.items() if key != address}
    return dataclasses.replace(crm, suppressions=suppressions), {
        "address": address,
        "released": block.reason.value,
        "evidence": evidence,
    }


def _check_second_thoughts(crm: CrmState, block: Suppression, message_id: MessageId | None) -> None:
    """An opt-out is released only when the same person writes back after it, as a reply, and
    has said nothing since. An erasure request makes it permanent."""
    address = block.address
    if any(_mailbox(task.address) == _mailbox(address) for task in crm.erasure_tasks.values()):
        raise CommandRejected(
            f"{address} asked for erasure of their data; the opt-out is permanent"
        )
    if message_id is None:
        raise CommandRejected(
            "an opt-out is released only by a later message from the same address: "
            "message_id is required"
        )
    message = crm.messages.get(message_id)
    if message is None or message.direction is not Direction.INBOUND or message.sender != address:
        raise CommandRejected(f"message {message_id} is not an inbound message from {address}")
    category = crm.classifications[message_id].category
    if category is not Category.REPLY:
        raise CommandRejected(f"message {message_id} is classified {category}, not reply")
    if message.at <= block.at:
        raise CommandRejected(
            f"message {message_id} was written at {message.at}, not after the opt-out at {block.at}"
        )
    later = [
        other
        for other in crm.messages.values()
        if other.direction is Direction.INBOUND
        and _mailbox(other.sender) == _mailbox(address)
        and crm.classifications[other.id].category.is_human
        and other.id != message_id
        and other.at >= message.at
    ]
    if later:
        latest = max(later, key=lambda other: other.at)
        raise CommandRejected(
            f"message {latest.id} from {address} is as recent as or later than {message_id}"
        )
