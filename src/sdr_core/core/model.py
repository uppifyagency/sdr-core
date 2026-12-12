"""Shared domain types. Every value is immutable and checks its own invariants on construction."""

import dataclasses
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import ClassVar
from urllib.parse import urlsplit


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


# Research: what the agent learned about a prospect before the first email. Defined before
# Prospect because a prospect holds its dossier.

# Most words per note field (per item for details). The first email is written from these
# notes only, so each one stays as short as a sentence said aloud.
NOTE_WORDS: Mapping[str, int] = {
    "read": 25,
    "for_whom": 15,
    "details": 6,
    "occasion": 15,
    "quote": 25,
    "link": 30,
}
NOTE_DETAILS = (2, 3)
MAX_SOURCES = 20


def _words(label: str, text: str) -> None:
    if not text.strip():
        raise ValueError(f"{label} must not be blank")
    count, cap = len(text.split()), NOTE_WORDS[label.partition("[")[0]]
    if count > cap:
        raise ValueError(
            f"{label}: {count} words, at most {cap}. Write it as you would say it aloud, "
            "without materials or numbers: the details stay in hook and angle"
        )


def _chars(label: str, text: str, low: int, high: int) -> None:
    if not low <= len(text.strip()) <= high:
        raise ValueError(f"{label} must be {low} to {high} characters, got {len(text.strip())}")


def is_public_url(text: str) -> bool:
    """An http(s) URL with a dotted host and no whitespace."""
    if not re.fullmatch(r"https?://\S+", text, re.IGNORECASE):
        return False
    try:
        host = urlsplit(text).hostname
    except ValueError:
        return False
    return host is not None and "." in host.strip(".")


@dataclass(frozen=True)
class Notes:
    """The agent's own words after closing the pages: the only input of the first email."""

    read: str
    for_whom: str
    details: tuple[str, ...]
    occasion: str | None = None
    quote: str | None = None
    link: str | None = None

    def __post_init__(self) -> None:
        low, high = NOTE_DETAILS
        if not low <= len(self.details) <= high:
            raise ValueError(f"details must list {low} to {high} items, got {len(self.details)}")
        for i, item in enumerate(self.details):
            _words(f"details[{i}]", item)
        for name in ("read", "for_whom", "occasion", "quote", "link"):
            value = getattr(self, name)
            if value is not None:
                _words(name, value)


@dataclass(frozen=True)
class Persona:
    role: str
    name: str | None = None

    def __post_init__(self) -> None:
        _chars("persona.role", self.role, 1, 200)
        if self.name is not None:
            _chars("persona.name", self.name, 1, 200)


@dataclass(frozen=True)
class Research:
    what_they_do: str
    hook: str
    persona: Persona
    language: str  # ISO 639-1
    angle: str
    material: str  # what they already publish that our work would build on, and where
    current_solution: str  # whether they already have what we sell, and where you looked
    sources: tuple[str, ...]  # public pages the facts come from
    notes: Notes | None = None  # incomplete snapshots must return to research

    def __post_init__(self) -> None:
        _chars("what_they_do", self.what_they_do, 40, 1500)
        _chars("hook", self.hook, 30, 1500)
        _chars("angle", self.angle, 1, 1500)
        _chars("material", self.material, 20, 500)
        _chars("current_solution", self.current_solution, 20, 500)
        if not re.fullmatch(r"[a-z]{2}", self.language):
            raise ValueError(f"language must be two lowercase letters, got {self.language!r}")
        if not 1 <= len(self.sources) <= MAX_SOURCES:
            raise ValueError(f"sources must list 1 to {MAX_SOURCES} URLs")
        for url in self.sources:
            if not is_public_url(url):
                raise ValueError(f"source must be a public http(s) URL, got {url[:80]!r}")


@dataclass(frozen=True)
class Dossier:
    """Observations only: the score is recomputed from the current policy whenever needed."""

    research: Research
    choices: Mapping[str, str]  # axis -> chosen level
    at: datetime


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
    dossier: Dossier | None = None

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
class ProspectingBlock:
    market: str
    day: date  # local date at admission, independent of later profile changes
    region: str
    prospect_ids: tuple[ProspectId, ...]
    evidence: str
    at: datetime
    region_reason: str | None = None


@dataclass(frozen=True)
class CrmState:
    prospects: Mapping[ProspectId, Prospect] = field(default_factory=dict)
    messages: Mapping[MessageId, Message] = field(default_factory=dict)
    outbox: Mapping[OutreachId, Outreach] = field(default_factory=dict)
    prospecting: tuple[ProspectingBlock, ...] = ()

    def __post_init__(self) -> None:
        for name, entries in (
            ("prospects", self.prospects),
            ("messages", self.messages),
            ("outbox", self.outbox),
        ):
            for key, value in entries.items():
                if key != value.id:
                    raise ValueError(f"{name} key {key!r} differs from its id {value.id!r}")
