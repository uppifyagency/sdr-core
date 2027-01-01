"""Command log: every state change is a command, applied at most once per commandId."""

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Generic, TypeAlias, TypeVar

from sdr_core.core import activity, evidence, inbound, notes, recipients, work
from sdr_core.core.codec import JsonObject, decode, encode
from sdr_core.core.experiment_types import DeclareExperiment
from sdr_core.core.inbound import IngestMessage
from sdr_core.core.model import (
    Attempt,
    Category,
    CommandId,
    CommandIdReused,
    CommandRejected,
    CrmState,
    Direction,
    ExtraAttempt,
    Outreach,
    OutreachStatus,
    SendingPolicy,
    SequenceStep,
    ThreadId,
)
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.prospecting import (
    CloseContactCheck,
    RecordProspecting,
    close_contact_check,
    start_extra,
)
from sdr_core.core.prospects import (
    AddProspect,
    ClassifyProspect,
    EditProspect,
    add_prospect,
    admit_edit,
    admit_prospect,
    classify_prospect,
    edit_prospect,
)
from sdr_core.core.research import RecordDossier
from sdr_core.core.send_policy import (
    MailboxScan,
    MailboxSync,
    ReleaseMailHold,
    begin_mailbox_sync,
    configure_sending,
    record_mailbox_sync,
    release_mail_hold,
)
from sdr_core.core.sequence import (
    CloseSequence,
    PauseFollowUps,
    PrepareReferral,
    PrepareReply,
    PrepareStep,
    RecordOutcome,
    Reserve,
    ResumeFollowUps,
    ResumeHistory,
    SkipFollowUp,
    admit_outcome,
    admit_reply,
    admit_reserve,
    admit_step,
    close_sequence,
    content_hash,
    pause_follow_ups,
    prepare_referral,
    prepare_reply,
    prepare_step,
    record_outcome,
    reserve,
    resume_follow_ups,
    resume_history,
    skip_follow_up,
)
from sdr_core.core.suppression import (
    CloseErasureTask,
    RecordErasureRequest,
    ReleaseRecipient,
    SuppressRecipient,
    close_erasure_task,
    record_erasure_request,
    release_recipient,
    suppress_recipient,
)

P = TypeVar("P")


@dataclass(frozen=True)
class Command:
    command_id: CommandId
    type: str
    at: datetime
    payload: JsonObject

    @classmethod
    def parse_untrusted(cls, data: object) -> "Command":
        """Use for HTTP and model inputs. Only the local administrator binds a profile."""
        if isinstance(data, dict) and data.get("type") in (
            "start_extra_search",
            "classify_prospect",
            "recover_source_lot",
            "finish_source_lot",
            "configure_operations",
            "configure_sending",
            "resume_history",
            "begin_mailbox_sync",
            "record_mailbox_sync",
            "release_mail_hold",
            "close_set_aside",
            "confirm_notes",
            "ingest_message",
            "outcome",
        ):
            raise CommandRejected(
                "command requires a trusted local administrator or mailbox adapter"
            )
        command = cls.parse(data)
        if (
            command.type == "record_source_lot"
            and decode(work.RecordSourceLot, command.payload).block.extra_id
        ):
            raise CommandRejected("extra search requires a trusted host")
        return command

    @classmethod
    def parse(cls, data: object) -> "Command":
        command = decode(cls, data)
        if command.type not in HANDLERS:
            raise CommandRejected(f"unknown command type {command.type!r}")
        return command


@dataclass(frozen=True)
class LedgerEntry:
    command: Command
    content_fingerprint: str
    result: JsonObject
    revision: int


Ledger: TypeAlias = Mapping[CommandId, LedgerEntry]


@dataclass(frozen=True)
class Applied:
    crm: CrmState
    ledger: Ledger
    result: JsonObject
    replayed: bool


@dataclass(frozen=True)
class Handler(Generic[P]):
    payload: type[P]
    # Handlers take the time only from `at`.
    run: Callable[[CrmState, P, datetime], tuple[CrmState, JsonObject]]
    # Checked once, when a new command is accepted. Replay skips it, so a rule added later
    # never refuses a command the ledger already holds.
    admit: Callable[[CrmState, P, datetime], None] | None = None


def fingerprint(command: Command) -> str:
    content = encode(command)
    assert isinstance(content, dict)
    del content["at"]
    canonical = json.dumps(
        content, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def replay(ledger: Ledger, command: Command) -> JsonObject | None:
    entry = ledger.get(command.command_id)
    if entry is None:
        return None
    if entry.content_fingerprint != fingerprint(command):
        raise CommandIdReused(f"command id {command.command_id} was used with different content")
    return entry.result


def _run(crm: CrmState, command: Command) -> tuple[CrmState, JsonObject]:
    handler = HANDLERS.get(command.type)
    if handler is None:
        raise CommandRejected(f"unknown command type {command.type!r}")
    payload = decode(handler.payload, command.payload, "$.payload")
    return handler.run(crm, payload, command.at)


def _verify_quotes(crm: CrmState, ledger: Ledger, pid: str) -> None:
    """Only the first accepted ingest holds the original text, never a later duplicate."""
    deal = crm.deals[pid]
    sources = {}
    boxes = work.rules_of(crm).profile.mailboxes
    for proof in (*deal.qualification.values(), deal.request):
        if not proof:
            continue
        key = proof.message_id
        message = crm.messages.get(key)
        if (
            not message
            or message.direction != Direction.INBOUND
            or message.sender in {boxes.send, boxes.owner, *boxes.read_only}
            or message.prospect_ids != (pid,)
            or key in crm.reviewed
            or key not in crm.classifications
            or crm.classifications[key].category != Category.REPLY
        ):
            raise CommandRejected("qualification requires a linked prospect reply")
        if key not in sources:
            first = min(
                (
                    entry
                    for entry in ledger.values()
                    if entry.command.type == "ingest_message"
                    and entry.command.payload.get("id") == key
                ),
                key=lambda entry: entry.revision,
                default=None,
            )
            sources[key] = (
                inbound.evidence_text(first.command.payload.get("body", "")) if first else ""
            )
        if proof.quote not in sources[key]:
            raise CommandRejected("qualification quote missing from the prospect's reply")


def apply(crm: CrmState, ledger: Ledger, command: Command, revision: int) -> Applied:
    previous = replay(ledger, command)
    if previous is not None:
        return Applied(crm, ledger, previous, replayed=True)
    handler = HANDLERS.get(command.type)
    if handler is not None and handler.admit is not None:
        handler.admit(crm, decode(handler.payload, command.payload, "$.payload"), command.at)
    updated, result = _run(crm, command)
    if command.type in ("update_deal", "confirm_reply") and (
        command.payload.get("qualification") or command.payload.get("request")
    ):
        _verify_quotes(updated, ledger, result["prospectId"])
    entry = LedgerEntry(command, fingerprint(command), result, revision)
    return Applied(updated, {**ledger, command.command_id: entry}, result, replayed=False)


def _legacy_send(crm: CrmState, entry: LedgerEntry) -> CrmState:
    """Fold previously committed sending-only facts. Never registered as a live handler."""
    command, result = entry.command, entry.result
    if not crm.policy or entry.content_fingerprint != fingerprint(command):
        raise CommandRejected("inconsistent historical command")
    if command.type == "prepare_step":
        draft = decode(PrepareStep, command.payload)
        subject = decode(str, result.get("subject"))
        digest = content_hash(draft.to, subject, draft.body)
        if (
            result.get("outreachId") != draft.outreach_id
            or result.get("status") != "ready"
            or result.get("contentHash") != digest
            or draft.prospect_id not in crm.prospects
        ):
            raise CommandRejected("inconsistent historical preparation")
        if draft.outreach_id in crm.outbox:
            return crm
        item = Outreach(
            draft.outreach_id,
            draft.prospect_id,
            draft.to,
            subject,
            draft.body,
            SequenceStep(draft.step),
            digest,
            command.at,
            thread_id=ThreadId(result["threadId"]) if "threadId" in result else None,
            farewell=draft.farewell if draft.step == len(crm.policy.step_days) else None,
        )
    else:
        reserved = decode(Reserve, command.payload)
        draft_item = crm.outbox.get(reserved.outreach_id)
        if (
            not draft_item
            or draft_item.content_hash != reserved.content_hash
            or result
            != {
                "status": "sending",
                "attemptId": reserved.attempt_id,
                "outreachId": reserved.outreach_id,
            }
        ):
            raise CommandRejected("inconsistent historical reservation")
        if draft_item.attempts and draft_item.attempts[-1].id == reserved.attempt_id:
            return crm
        item = replace(
            draft_item.advance(OutreachStatus.SENDING),
            attempts=(*draft_item.attempts, Attempt(reserved.attempt_id, command.at)),
        )
    return replace(crm, outbox={**crm.outbox, item.id: item})


def rebuild(entries: Iterable[LedgerEntry]) -> CrmState:
    crm = CrmState()
    for entry in sorted(entries, key=lambda entry: entry.revision):
        if crm.operations is None and entry.command.type in ("prepare_step", "reserve"):
            crm = _legacy_send(crm, entry)
        elif entry.command.type == "update_deal" and "missing" not in entry.result:
            payload = decode(work.UpdateDeal, entry.command.payload, "$.payload")
            crm, _ = work.update_deal(crm, payload, entry.command.at, legacy=True)
        elif entry.command.type == "ingest_message":
            # What the message meant on arrival, even if the rules have changed since.
            payload = decode(IngestMessage, entry.command.payload, "$.payload")
            extra = ("ownerMail", "ownerNote")
            known = inbound.recorded({k: v for k, v in entry.result.items() if k not in extra})
            crm, _ = activity.ingest_message(
                crm,
                payload,
                entry.command.at,
                known,
                track_owner="ownerMail" in entry.result,
                track_notes="ownerNote" in entry.result,
            )
        else:
            crm, _ = _run(crm, entry.command)
    return crm


HANDLERS: Mapping[str, Handler[Any]] = {
    "add_prospect": Handler(AddProspect, add_prospect, admit_prospect),
    "configure_operations": Handler(OperationsProfile, activity.configure_operations),
    "resolve_non_commercial": Handler(
        activity.ResolveNonCommercial, activity.resolve_non_commercial
    ),
    "confirm_reply": Handler(activity.ConfirmReply, activity.confirm_reply),
    "close_set_aside": Handler(activity.CloseSetAside, activity.close_set_aside),
    "set_second_contact": Handler(recipients.SetSecondContact, recipients.set_second_contact),
    "prepare_referral": Handler(PrepareReferral, prepare_referral),
    "prepare_reply": Handler(PrepareReply, prepare_reply, admit_reply),
    "resume_history": Handler(ResumeHistory, resume_history),
    "configure_sending": Handler(SendingPolicy, configure_sending),
    "begin_mailbox_sync": Handler(MailboxScan, begin_mailbox_sync),
    "record_mailbox_sync": Handler(MailboxSync, record_mailbox_sync),
    "release_mail_hold": Handler(ReleaseMailHold, release_mail_hold),
    "prepare_step": Handler(PrepareStep, prepare_step, admit_step),
    "reserve": Handler(Reserve, reserve, admit_reserve),
    "outcome": Handler(RecordOutcome, record_outcome, admit_outcome),
    "close_sequence": Handler(CloseSequence, close_sequence),
    "skip_follow_up": Handler(SkipFollowUp, skip_follow_up),
    "pause_follow_ups": Handler(PauseFollowUps, pause_follow_ups),
    "resume_follow_ups": Handler(ResumeFollowUps, resume_follow_ups),
    "ingest_message": Handler(IngestMessage, activity.ingest_message),
    "suppress_recipient": Handler(SuppressRecipient, suppress_recipient),
    "record_erasure_request": Handler(RecordErasureRequest, record_erasure_request),
    "close_erasure_task": Handler(CloseErasureTask, close_erasure_task),
    "release_recipient": Handler(ReleaseRecipient, release_recipient),
    "park": Handler(work.Park, work.park),
    "apply_note": Handler(notes.ApplyNote, notes.apply_note),
    "confirm_notes": Handler(notes.ConfirmNotes, notes.confirm_notes),
    "park_batch": Handler(work.ParkBatch, work.park_batch),
    "record_report": Handler(work.RecordReport, work.record_report),
    "update_deal": Handler(work.UpdateDeal, work.update_deal),
    "declare_experiment": Handler(DeclareExperiment, work.declare_experiment),
    "classify_prospect": Handler(ClassifyProspect, classify_prospect),
    "edit_prospect": Handler(EditProspect, edit_prospect, admit_edit),
    "review_dossier": Handler(evidence.ReviewDossier, evidence.review_dossier),
    "record_dossier": Handler(RecordDossier, work.record_dossier),
    "start_extra_search": Handler(ExtraAttempt, start_extra, work.admit_extra),
    "record_prospecting": Handler(RecordProspecting, work.record_prospecting),
    "close_contact_check": Handler(CloseContactCheck, close_contact_check),
    "recover_source_lot": Handler(
        work.RecoverSourceLot, work.record_source_lot, work.admit_source_lot
    ),
    "finish_source_lot": Handler(
        work.FinishSourceLot, work.record_source_lot, work.admit_source_lot
    ),
    "record_source_lot": Handler(
        work.RecordSourceLot, work.record_source_lot, work.admit_source_lot
    ),
}
