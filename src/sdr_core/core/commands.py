"""Command log: every state change is a command, applied at most once per commandId."""

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Generic, TypeAlias, TypeVar

from sdr_core.core.codec import JsonObject, decode, encode
from sdr_core.core.inbound import IngestMessage, ingest_message
from sdr_core.core.model import CommandId, CommandIdReused, CommandRejected, CrmState
from sdr_core.core.prospecting import RecordProspecting, record_prospecting
from sdr_core.core.prospects import AddProspect, EditProspect, add_prospect, edit_prospect
from sdr_core.core.research import RecordDossier, record_dossier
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
    "ingest_message": Handler(IngestMessage, ingest_message),
    "suppress_recipient": Handler(SuppressRecipient, suppress_recipient),
    "record_erasure_request": Handler(RecordErasureRequest, record_erasure_request),
    "close_erasure_task": Handler(CloseErasureTask, close_erasure_task),
    "release_recipient": Handler(ReleaseRecipient, release_recipient),
    "edit_prospect": Handler(EditProspect, edit_prospect),
    "record_dossier": Handler(RecordDossier, record_dossier),
    "record_prospecting": Handler(RecordProspecting, record_prospecting),
}
