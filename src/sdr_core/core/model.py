"""Shared domain types. Every value is immutable and checks its own invariants on construction."""

import dataclasses
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import ClassVar


class Id(str):
    PATTERN: ClassVar[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,199}")

    def __new__(cls, value: str) -> "Id":
        if not isinstance(value, str) or not cls.PATTERN.fullmatch(value):
            raise ValueError(f"invalid {cls.__name__}: {value!r}")
        return super().__new__(cls, value)


class ProspectId(Id):
    pass


class MessageId(Id):
    pass


class OutreachId(Id):
    pass


class AttemptId(Id):
    pass


class ThreadId(Id):
    pass


class SegmentId(Id):
    pass


class CommandId(Id):
    PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,149}")


class CommandRejected(ValueError):
    pass


class CommandIdReused(CommandRejected):
    pass


class EmailAddress(str):
    PATTERN: ClassVar[re.Pattern[str]] = re.compile(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+")

    def __new__(cls, value: str) -> "EmailAddress":
        normalized = value.strip().lower() if isinstance(value, str) else ""
        if not cls.PATTERN.fullmatch(normalized):
            raise ValueError(f"invalid email address: {value!r}")
        return super().__new__(cls, normalized)


class Stage(StrEnum):
    TO_CONTACT = "to_contact"
    CONTACTED = "contacted"
    REPLIED = "replied"


class Direction(StrEnum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"


@dataclass(frozen=True)
class Contact:
    email: EmailAddress
    name: str | None = None
    role: str | None = None


@dataclass(frozen=True)
class Prospect:
    id: ProspectId
    name: str
    contacts: tuple[Contact, ...]
    created_at: datetime
    stage: Stage = Stage.TO_CONTACT
    website: str | None = None
    country: str | None = None
    segment: SegmentId | None = None

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("prospect name must not be blank")
        if not self.contacts:
            raise ValueError("prospect needs at least one contact")
        emails = [contact.email for contact in self.contacts]
        if len(set(emails)) != len(emails):
            raise ValueError("prospect contact emails must be unique")


@dataclass(frozen=True)
class Message:
    id: MessageId
    direction: Direction
    sender: EmailAddress
    to: tuple[EmailAddress, ...]
    subject: str
    at: datetime
    cc: tuple[EmailAddress, ...] = ()
    thread_id: ThreadId | None = None
    prospect_ids: tuple[ProspectId, ...] = ()


@dataclass(frozen=True)
class SequenceStep:
    KIND: ClassVar[str] = "step"
    number: int

    def __post_init__(self) -> None:
        if self.number < 1:
            raise ValueError("sequence step number must be at least 1")


@dataclass(frozen=True)
class Reply:
    KIND: ClassVar[str] = "reply"
    message_id: MessageId


Purpose = SequenceStep | Reply


class OutreachStatus(StrEnum):
    READY = "ready"
    SENDING = "sending"
    SENT = "sent"
    FAILED = "failed"
    UNKNOWN = "unknown"
    STOPPED = "stopped"


TRANSITIONS: Mapping[OutreachStatus, frozenset[OutreachStatus]] = {
    OutreachStatus.READY: frozenset({OutreachStatus.SENDING, OutreachStatus.STOPPED}),
    OutreachStatus.SENDING: frozenset(
        {OutreachStatus.SENT, OutreachStatus.FAILED, OutreachStatus.UNKNOWN}
    ),
    OutreachStatus.UNKNOWN: frozenset({OutreachStatus.SENT, OutreachStatus.FAILED}),
    OutreachStatus.SENT: frozenset(),
    OutreachStatus.FAILED: frozenset(),
    OutreachStatus.STOPPED: frozenset(),
}


class IllegalTransition(ValueError):
    pass


class AttemptOutcome(StrEnum):
    SENT = "sent"
    FAILED = "failed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Attempt:
    id: AttemptId
    reserved_at: datetime
    outcome: AttemptOutcome | None = None
    outcome_at: datetime | None = None


@dataclass(frozen=True)
class Outreach:
    id: OutreachId
    prospect_id: ProspectId
    to: EmailAddress
    subject: str
    body: str
    purpose: Purpose
    content_hash: str
    created_at: datetime
    status: OutreachStatus = OutreachStatus.READY
    attempts: tuple[Attempt, ...] = ()
    thread_id: ThreadId | None = None

    def advance(self, to: OutreachStatus) -> "Outreach":
        if to not in TRANSITIONS[self.status]:
            raise IllegalTransition(f"outreach {self.id} cannot go from {self.status} to {to}")
        return dataclasses.replace(self, status=to)


@dataclass(frozen=True)
class CrmState:
    prospects: Mapping[ProspectId, Prospect] = field(default_factory=dict)
    messages: Mapping[MessageId, Message] = field(default_factory=dict)
    outbox: Mapping[OutreachId, Outreach] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name, entries in (
            ("prospects", self.prospects),
            ("messages", self.messages),
            ("outbox", self.outbox),
        ):
            for key, value in entries.items():
                if key != value.id:
                    raise ValueError(f"{name} key {key!r} differs from its id {value.id!r}")
