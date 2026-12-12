"""Command log: every state change is a command, applied at most once per commandId."""

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Generic, TypeAlias, TypeVar

from sdr_core.core import activity, work
from sdr_core.core.codec import JsonObject, decode, encode
from sdr_core.core.experiment_types import DeclareExperiment
from sdr_core.core.inbound import IngestMessage
from sdr_core.core.model import CommandId, CommandIdReused, CommandRejected, CrmState, SendingPolicy
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.prospecting import RecordProspecting
from sdr_core.core.prospects import AddProspect, EditProspect, add_prospect, edit_prospect
from sdr_core.core.research import RecordDossier
from sdr_core.core.send_policy import MailboxSync, configure_sending, record_mailbox_sync
from sdr_core.core.sequence import (
    PauseFollowUps,
    PrepareReply,
    PrepareStep,
    RecordOutcome,
    Reserve,
    ResumeFollowUps,
    ResumeHistory,
    pause_follow_ups,
    prepare_reply,
    prepare_step,
    record_outcome,
    reserve,
    resume_follow_ups,
    resume_history,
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
            "configure_operations",
            "configure_sending",
            "resume_history",
        ):
            raise CommandRejected("configuration requires a trusted local administrator")
        return cls.parse(data)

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


def apply(crm: CrmState, ledger: Ledger, command: Command, revision: int) -> Applied:
    previous = replay(ledger, command)
    if previous is not None:
        return Applied(crm, ledger, previous, replayed=True)
    updated, result = _run(crm, command)
    entry = LedgerEntry(command, fingerprint(command), result, revision)
    return Applied(updated, {**ledger, command.command_id: entry}, result, replayed=False)


def rebuild(entries: Iterable[LedgerEntry]) -> CrmState:
    crm = CrmState()
    for entry in sorted(entries, key=lambda entry: entry.revision):
        crm, _ = _run(crm, entry.command)
    return crm


HANDLERS: Mapping[str, Handler[Any]] = {
    "add_prospect": Handler(AddProspect, add_prospect),
    "configure_operations": Handler(OperationsProfile, activity.configure_operations),
    "resolve_non_commercial": Handler(
        activity.ResolveNonCommercial, activity.resolve_non_commercial
    ),
    "prepare_reply": Handler(PrepareReply, prepare_reply),
    "resume_history": Handler(ResumeHistory, resume_history),
    "configure_sending": Handler(SendingPolicy, configure_sending),
    "record_mailbox_sync": Handler(MailboxSync, record_mailbox_sync),
    "prepare_step": Handler(PrepareStep, prepare_step),
    "reserve": Handler(Reserve, reserve),
    "outcome": Handler(RecordOutcome, record_outcome),
    "pause_follow_ups": Handler(PauseFollowUps, pause_follow_ups),
    "resume_follow_ups": Handler(ResumeFollowUps, resume_follow_ups),
    "ingest_message": Handler(IngestMessage, activity.ingest_message),
    "suppress_recipient": Handler(SuppressRecipient, suppress_recipient),
    "record_erasure_request": Handler(RecordErasureRequest, record_erasure_request),
    "close_erasure_task": Handler(CloseErasureTask, close_erasure_task),
    "release_recipient": Handler(ReleaseRecipient, release_recipient),
    "park": Handler(work.Park, work.park),
    "park_batch": Handler(work.ParkBatch, work.park_batch),
    "record_report": Handler(work.RecordReport, work.record_report),
    "update_deal": Handler(work.UpdateDeal, work.update_deal),
    "declare_experiment": Handler(DeclareExperiment, work.declare_experiment),
    "edit_prospect": Handler(EditProspect, edit_prospect),
    "record_dossier": Handler(RecordDossier, work.record_dossier),
    "record_prospecting": Handler(RecordProspecting, work.record_prospecting),
}
