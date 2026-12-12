"""Shared domain types. Every value is immutable and checks its own invariants on construction."""

import dataclasses
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time
from enum import StrEnum
from functools import cache
from itertools import pairwise
from typing import TYPE_CHECKING, ClassVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if TYPE_CHECKING:
    from sdr_core.profile.calendar import BusinessCalendar
    from sdr_core.profile.schema import Profile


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
class Receipt:
    provider_id: MessageId  # id of the sent copy as the mailbox lists it
    accepted_at: datetime
    thread_id: ThreadId | None = None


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
    receipt: Receipt | None = None
    farewell: str | None = None

    def advance(self, to: OutreachStatus) -> "Outreach":
        if to not in TRANSITIONS[self.status]:
            raise IllegalTransition(f"outreach {self.id} cannot go from {self.status} to {to}")
        return dataclasses.replace(self, status=to)


@dataclass(frozen=True)
class FollowUpPause:
    since: datetime
    reason: str

    def __post_init__(self) -> None:
        if not self.reason.strip():
            raise ValueError("pause reason must not be blank")


CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9](?:[.][0-9]{1,6})?)?")


def _clock(value: str, name: str) -> time:
    if not CLOCK.fullmatch(value):
        raise ValueError(f"{name} must be HH:MM, got {value!r}")
    return time.fromisoformat(value)


def _window_time(value: time) -> str:
    return value.isoformat() if value.second or value.microsecond else value.strftime("%H:%M")


def _closure(value: str) -> tuple[int, int] | date:
    try:
        if re.fullmatch(r"\d{2}-\d{2}", value):
            yearly = date.fromisoformat("2001-" + value)  # a non-leap year rejects 02-29
            return (yearly.month, yearly.day)
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return date.fromisoformat(value)
    except ValueError:
        pass
    raise ValueError(f"closure must be MM-DD or YYYY-MM-DD, got {value!r}")


@dataclass(frozen=True)
class SendingPolicy:
    """The profile values the send policy needs, in a form the command log can store."""

    timezone: str
    workdays: tuple[int, ...]  # 0 = Monday
    national_holidays: tuple[str, ...]
    closures: tuple[str, ...]  # "MM-DD" every year or "YYYY-MM-DD" once
    window_start: str  # "HH:MM", local time
    window_end: str
    step_days: tuple[int, ...]  # calendar days from step 1
    daily_ramp: tuple[int, ...]  # daily cap per week of sending
    ramp_restart_idle_workdays: int
    per_domain_daily: int
    mailbox_freshness_minutes: int
    burst_limit: int
    burst_window_minutes: int
    shared_domains: tuple[str, ...] = ()  # webmail domains exempt from per_domain_daily

    def __post_init__(self) -> None:
        from sdr_core.profile.holidays import NATIONAL_SETS

        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise ValueError(f"unknown timezone {self.timezone!r}") from None
        if not self.workdays or len(set(self.workdays)) != len(self.workdays):
            raise ValueError("workdays must be non-empty and unique")
        if any(not 0 <= day <= 6 for day in self.workdays):
            raise ValueError("workdays must be 0 (Monday) to 6 (Sunday)")
        unknown = [name for name in self.national_holidays if name not in NATIONAL_SETS]
        if unknown:
            raise ValueError(f"unknown national holiday set {unknown[0]!r}")
        for closure in self.closures:
            _closure(closure)
        if _clock(self.window_end, "window_end") <= _clock(self.window_start, "window_start"):
            raise ValueError("window_end must be after window_start")
        if not self.step_days or self.step_days[0] != 0:
            raise ValueError("step_days must start with 0")
        if any(after <= before for before, after in pairwise(self.step_days)):
            raise ValueError("step_days must be strictly increasing")
        if not self.daily_ramp or any(cap < 1 for cap in self.daily_ramp):
            raise ValueError("daily_ramp must be non-empty and positive")
        for name in (
            "ramp_restart_idle_workdays",
            "per_domain_daily",
            "mailbox_freshness_minutes",
            "burst_limit",
            "burst_window_minutes",
        ):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be at least 1")

        if max(self.mailbox_freshness_minutes, self.burst_window_minutes) > 1440:
            raise ValueError("minute limits cannot exceed 1440")

    @classmethod
    def from_profile(cls, profile: "Profile") -> "SendingPolicy":
        calendar = profile.calendar
        return cls(
            timezone=calendar.tz.key,
            workdays=tuple(sorted(calendar.workdays)),
            national_holidays=calendar.national,
            closures=tuple(
                sorted(f"{month:02d}-{day:02d}" for month, day in calendar.closures_yearly)
            )
            + tuple(sorted(day.isoformat() for day in calendar.closures_once)),
            window_start=_window_time(calendar.window.start),
            window_end=_window_time(calendar.window.end),
            step_days=profile.sequence.step_days,
            daily_ramp=profile.caps.daily_ramp,
            ramp_restart_idle_workdays=profile.caps.ramp_restart_idle_workdays,
            per_domain_daily=profile.caps.per_domain_daily,
            mailbox_freshness_minutes=int(profile.caps.mailbox_freshness.total_seconds() // 60),
            burst_limit=profile.burst.limit,
            burst_window_minutes=int(profile.burst.window.total_seconds() // 60),
        )

    def calendar(self) -> "BusinessCalendar":
        return _calendar(self)


@cache
def _calendar(policy: SendingPolicy) -> "BusinessCalendar":
    from sdr_core.profile.calendar import BusinessCalendar, SendWindow

    closures = [_closure(closure) for closure in policy.closures]
    return BusinessCalendar(
        tz=ZoneInfo(policy.timezone),
        workdays=frozenset(policy.workdays),
        national=policy.national_holidays,
        closures_yearly=frozenset(c for c in closures if isinstance(c, tuple)),
        closures_once=frozenset(c for c in closures if isinstance(c, date)),
        window=SendWindow(
            _clock(policy.window_start, "window_start"), _clock(policy.window_end, "window_end")
        ),
    )


@dataclass(frozen=True)
class CrmState:
    prospects: Mapping[ProspectId, Prospect] = field(default_factory=dict)
    messages: Mapping[MessageId, Message] = field(default_factory=dict)
    outbox: Mapping[OutreachId, Outreach] = field(default_factory=dict)
    policy: SendingPolicy | None = None
    mailbox_synced_at: datetime | None = None
    follow_up_pause: FollowUpPause | None = None

    def __post_init__(self) -> None:
        for name, entries in (
            ("prospects", self.prospects),
            ("messages", self.messages),
            ("outbox", self.outbox),
        ):
            for key, value in entries.items():
                if key != value.id:
                    raise ValueError(f"{name} key {key!r} differs from its id {value.id!r}")
