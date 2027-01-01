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
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sdr_core.core.codec import JsonValue

if TYPE_CHECKING:
    from sdr_core.profile.calendar import BusinessCalendar
    from sdr_core.profile.schema import Profile

from sdr_core.core.deals import Deal
from sdr_core.core.experiment_types import Experiment
from sdr_core.core.identity import EmailAddress, Id, MessageId, ProspectId
from sdr_core.core.operations_profile import OperationsProfile


class OutreachId(Id):
    pass


class AttemptId(Id):
    pass


class ThreadId(Id):
    pass


class SegmentId(Id):
    pass


class SourceKey(Id):
    """The key an external prospect source gives a company. Opaque to the CRM."""


class RequestId(Id):
    pass


class ContactCheckId(Id):
    pass


class CommandId(Id):
    PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,149}")


class CommandRejected(ValueError):
    """`code` names the rule for counters. The message is for the person who reads it."""

    def __init__(self, message: str = "", code: str = "other") -> None:
        super().__init__(message)
        self.code = code


class CommandIdReused(CommandRejected):
    pass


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
class DecisionFact:
    query: str
    finding: str
    source: str
    confirmed: bool


class ReviewOutcome(StrEnum):
    REVISIT = "revisit"
    EXCLUDE = "exclude"
    OPPORTUNITY = "opportunity"


@dataclass(frozen=True)
class ReviewDossier:
    prospect_id: ProspectId
    name: str
    dossier_at: datetime
    previous_version: int
    outcome: ReviewOutcome
    facts: Mapping[str, DecisionFact]
    next_action: str


@dataclass(frozen=True)
class DossierReview:
    at: datetime
    review: ReviewDossier


@dataclass(frozen=True)
class Dossier:
    """Observations only: the score is recomputed from the current policy whenever needed."""

    research: Research
    choices: Mapping[str, str]  # axis -> chosen level
    at: datetime
    evidence: Mapping[str, DecisionFact] = field(
        default_factory=dict, metadata={"omit_empty": True}
    )
    identity: str | None = field(default=None, metadata={"omit_empty": True})
    # axis -> the source page that shows a level which opens step 1 only with proof
    level_sources: Mapping[str, str] = field(default_factory=dict, metadata={"omit_empty": True})
    # The day of the event or opening the dossier waits for, under the profile's occasion rule.
    occasion_date: date | None = field(default=None, metadata={"omit_empty": True})


@dataclass(frozen=True)
class PublicContact:
    email: EmailAddress
    source: str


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
    city: str | None = None
    source_key: SourceKey | None = None
    dossier_reviews: tuple[DossierReview, ...] = field(default=(), metadata={"omit_empty": True})
    second_contact: PublicContact | None = field(default=None, metadata={"omit_empty": True})

    @property
    def current_review(self) -> DossierReview | None:
        if (
            self.dossier_reviews
            and self.dossier
            and self.dossier_reviews[-1].review.dossier_at == self.dossier.at
        ):
            return self.dossier_reviews[-1]
        return None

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
    # When the CRM learned of it. `at` is the mail date, which can be days earlier.
    received_at: datetime | None = None
    owner_mail: bool = field(default=False, metadata={"omit_empty": True})
    pending_owner_check: bool = field(default=False, metadata={"omit_empty": True})
    contains_offer: bool = field(default=False, metadata={"omit_empty": True})


@dataclass(frozen=True)
class SequenceStep:
    KIND: ClassVar[str] = "step"
    number: int
    first_recipient: EmailAddress | None = field(default=None, metadata={"omit_empty": True})

    def __post_init__(self) -> None:
        if self.number < 1:
            raise ValueError("sequence step number must be at least 1")


@dataclass(frozen=True)
class Reply:
    KIND: ClassVar[str] = "reply"
    message_id: MessageId


@dataclass(frozen=True)
class Referral:
    KIND: ClassVar[str] = "referral"
    message_id: MessageId
    citation: str


Purpose = SequenceStep | Reply | Referral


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


# Reserved, with no confirmed result yet.
OPEN = (OutreachStatus.SENDING, OutreachStatus.UNKNOWN)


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
    later_sent_id: MessageId | None = field(default=None, metadata={"omit_empty": True})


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

    labels: Mapping[str, str] = field(default_factory=dict)
    arms: Mapping[str, str] = field(default_factory=dict)
    outside_experiment: str | None = None
    profile_digest: str | None = None
    context_digest: str | None = None

    def advance(self, to: OutreachStatus) -> "Outreach":
        if to not in TRANSITIONS[self.status]:
            raise IllegalTransition(f"outreach {self.id} cannot go from {self.status} to {to}")
        return dataclasses.replace(self, status=to)


class Category(StrEnum):
    """What an ingested message is. CATEGORY_RULES below gives each one its effects."""

    OUTBOUND = "outbound"  # sent by us
    REPLY = "reply"  # human message linked to a conversation
    REFUSAL = "refusal"  # "not interested"
    OPT_OUT = "opt_out"  # do not contact me, and every erasure request
    HARD_BOUNCE = "hard_bounce"
    SOFT_BOUNCE = "soft_bounce"
    AUTO_REPLY = "auto_reply"  # out of office and the like: not a person
    ADMIN = "admin"  # invoice or payment
    NON_COMMERCIAL = "non_commercial"  # newsletter, one-time code, security alert
    NEEDS_REVIEW = "needs_review"  # not enough to decide automatically

    @property
    def is_human(self) -> bool:
        return CATEGORY_RULES[self].human

    @property
    def halts_sequence(self) -> bool:
        return CATEGORY_RULES[self].halts_sequence

    @property
    def blocks(self) -> "SuppressionReason | None":
        return CATEGORY_RULES[self].blocks


class SuppressionReason(StrEnum):
    """Ordered weakest to strongest. A block only ever moves up this order."""

    REFUSAL = "refusal"  # the owner may release it with evidence
    OPT_OUT = "opt_out"  # released only when the same person writes back later
    HARD_BOUNCE = "hard_bounce"  # never released

    @property
    def rank(self) -> int:
        return list(SuppressionReason).index(self)


@dataclass(frozen=True)
class CategoryRule:
    human: bool
    halts_sequence: bool
    blocks: SuppressionReason | None = None


# A soft bounce halts the sequence only the second time for the same address (inbound.py).
# A non-commercial message halts it too: nobody has reviewed it yet, and a halt only withholds mail.
CATEGORY_RULES: Mapping[Category, CategoryRule] = {
    # CategoryRule(human, halts_sequence, blocks)
    Category.OUTBOUND: CategoryRule(False, False),
    Category.REPLY: CategoryRule(True, True),
    Category.REFUSAL: CategoryRule(True, True, SuppressionReason.REFUSAL),
    Category.OPT_OUT: CategoryRule(True, True, SuppressionReason.OPT_OUT),
    Category.HARD_BOUNCE: CategoryRule(False, True, SuppressionReason.HARD_BOUNCE),
    Category.SOFT_BOUNCE: CategoryRule(False, False),
    Category.AUTO_REPLY: CategoryRule(False, False),
    Category.ADMIN: CategoryRule(True, True),
    Category.NON_COMMERCIAL: CategoryRule(True, True),
    Category.NEEDS_REVIEW: CategoryRule(True, True),
}
if set(CATEGORY_RULES) != set(Category):
    raise RuntimeError("every Category needs exactly one row in CATEGORY_RULES")


@dataclass(frozen=True)
class Classification:
    message_id: MessageId
    category: Category
    evidence: str
    subjects: tuple[EmailAddress, ...]  # sender for human mail, failed recipients for bounces
    erasure_request: str | None = None  # the matched wording, only on an OPT_OUT
    referred: tuple[EmailAddress, ...] = field(default=(), metadata={"omit_empty": True})

    def __post_init__(self) -> None:
        if self.erasure_request is not None and self.category is not Category.OPT_OUT:
            raise ValueError("an erasure request is always an opt-out")


@dataclass(frozen=True)
class Suppression:
    address: EmailAddress
    reason: SuppressionReason
    evidence: str  # message id or the owner's note
    at: datetime
    message_id: MessageId | None = None


class ErasureTaskId(Id):
    pass


@dataclass(frozen=True)
class ErasureTask:
    """A GDPR erasure request: a to-do for the owner. Closed, never deleted."""

    id: ErasureTaskId
    address: EmailAddress
    prospect_ids: tuple[ProspectId, ...]
    request: str
    opened_at: datetime
    message_id: MessageId | None = None
    closed_at: datetime | None = None
    outcome: str | None = None

    def __post_init__(self) -> None:
        if (self.closed_at is None) != (self.outcome is None):
            raise ValueError("a closed erasure task needs both closed_at and outcome")


class Outcome(StrEnum):
    """How one candidate of a source request ended. A block counts its candidates by outcome."""

    DUPLICATE = "duplicate"
    EXCLUDED = "excluded"
    VERIFY_IDENTITY = "verify_identity"
    VERIFY_DATA = "verify_data"
    VERIFY_CONTACT = "verify_contact"
    CHAIN = "chain"
    ADMITTED = "admitted"
    DAILY_LIMIT = "daily_limit"
    DISCARDED = "discarded"
    VERIFY = "verify"


class ContactStatus(StrEnum):
    """What the source says about the contact address it looked for."""

    NONE = "none"  # not looked for
    FOUND = "found"
    NO_EMAIL = "no_email"
    ERROR = "error"
    BLOCKED = "blocked"


class CheckOutcome(StrEnum):
    RECOVERED = "recovered"  # the operator found a published address
    UNREACHABLE = "unreachable"
    EXCLUDED = "excluded"


@dataclass(frozen=True)
class ContactCheck:
    """A company whose contact address an operator must verify by hand. Closed, never deleted.
    It is not a prospect: only add_prospect creates one."""

    id: ContactCheckId
    request_id: RequestId
    source_key: SourceKey
    name: str
    website: str
    city: str
    country: str
    emails: tuple[str, ...]  # as the source listed them, not validated
    contact_status: ContactStatus
    opened_at: datetime
    closed_at: datetime | None = None
    outcome: CheckOutcome | None = None

    def __post_init__(self) -> None:
        if (self.closed_at is None) != (self.outcome is None):
            raise ValueError("a closed contact check needs both closed_at and outcome")


@dataclass(frozen=True)
class ExtraAttempt:
    id: RequestId
    market: str
    region: str
    segment: SegmentId
    observed_at: datetime
    short_remaining: int
    long_remaining: int
    short_reset: datetime
    long_reset: datetime


@dataclass(frozen=True)
class ProspectingBlock:
    market: str
    day: date  # local market slot, even when review finishes on a later day
    region: str
    prospect_ids: tuple[ProspectId, ...]
    evidence: str
    at: datetime
    region_reason: str | None = None
    request_id: RequestId | None = None
    screening: Mapping[Outcome, int] = field(default_factory=dict)
    extra: ExtraAttempt | None = field(default=None, metadata={"omit_empty": True})


@dataclass(frozen=True)
class SequenceClosure:
    prospect_id: ProspectId
    thread_id: ThreadId
    reason: str
    at: datetime


@dataclass(frozen=True)
class FollowUpSkip:
    prospect_id: ProspectId
    step: int
    reason: str
    at: datetime
    until: date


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
    step_days: tuple[int, ...]  # calendar days from step 1; a late step moves the next one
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
            shared_domains=profile.caps.shared_domains,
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
class Parked:
    reason: str
    until: date
    at: datetime
    # The date alone does not reopen the contact: it needs a complete dossier dated after `at`.
    requalify: bool = False
    # The same company as this prospect, which is the one worked.
    duplicate_of: ProspectId | None = field(default=None, metadata={"omit_empty": True})


class NoteOutcome(StrEnum):
    APPLY = "apply"
    ASK = "ask"
    REFUSE = "refuse"
    REQUEST = "request"


@dataclass(frozen=True)
class Blocked:
    address: EmailAddress
    reason: SuppressionReason


@dataclass(frozen=True)
class NoteReading:
    """What the agent understood of an owner note and what the CRM did with it."""

    outcome: NoteOutcome
    understood: str
    at: datetime
    question: str | None = None
    wont_do: tuple[str, ...] = field(default=(), metadata={"omit_empty": True})
    prospect_id: ProspectId | None = None
    results: tuple[JsonValue, ...] = field(default=(), metadata={"omit_empty": True})
    blocked: tuple[Blocked, ...] = field(default=(), metadata={"omit_empty": True})


@dataclass(frozen=True)
class OwnerNote:
    """Mail from the send mailbox to itself: the owner tells the agent what happened elsewhere.

    Only a copy read in the Sent folder proves the agent's own mailbox wrote it. Any other
    copy is kept with `invalid` set, so the owner learns that it did not count.
    """

    message_id: MessageId
    at: datetime
    text: str
    invalid: str | None = None
    reading: NoteReading | None = None
    confirmed: MessageId | None = None  # receipt of the report that told the owner

    @property
    def status(self) -> str:
        if self.invalid:
            return "invalid"
        return self.reading.outcome.value if self.reading else "unread"


@dataclass(frozen=True)
class CrmState:
    prospects: Mapping[ProspectId, Prospect] = field(default_factory=dict)
    messages: Mapping[MessageId, Message] = field(default_factory=dict)
    outbox: Mapping[OutreachId, Outreach] = field(default_factory=dict)
    prospecting: tuple[ProspectingBlock, ...] = ()
    classifications: Mapping[MessageId, Classification] = field(default_factory=dict)
    suppressions: Mapping[EmailAddress, Suppression] = field(default_factory=dict)
    erasure_tasks: Mapping[ErasureTaskId, ErasureTask] = field(default_factory=dict)
    policy: SendingPolicy | None = None
    mailbox_synced_at: datetime | None = None
    follow_up_pause: FollowUpPause | None = None
    experiments: tuple[Experiment, ...] = ()
    deals: Mapping[ProspectId, Deal] = field(default_factory=dict)
    parked: Mapping[ProspectId, Parked] = field(default_factory=dict)
    report_days: tuple[date, ...] = ()
    operations: OperationsProfile | None = None
    reviewed: tuple[MessageId, ...] = ()
    contact_checks: Mapping[ContactCheckId, ContactCheck] = field(default_factory=dict)
    sequence_closures: Mapping[EmailAddress, SequenceClosure] = field(
        default_factory=dict, metadata={"omit_empty": True}
    )
    follow_up_skips: Mapping[EmailAddress, FollowUpSkip] = field(
        default_factory=dict, metadata={"omit_empty": True}
    )
    owner_notes: Mapping[MessageId, OwnerNote] = field(
        default_factory=dict, metadata={"omit_empty": True}
    )

    def __post_init__(self) -> None:
        keyed: tuple[tuple[str, Mapping[str, object], str], ...] = (
            ("prospects", self.prospects, "id"),
            ("messages", self.messages, "id"),
            ("outbox", self.outbox, "id"),
            ("classifications", self.classifications, "message_id"),
            ("suppressions", self.suppressions, "address"),
            ("erasure_tasks", self.erasure_tasks, "id"),
            ("contact_checks", self.contact_checks, "id"),
            ("owner_notes", self.owner_notes, "message_id"),
        )
        for name, entries, attribute in keyed:
            for key, value in entries.items():
                if key != getattr(value, attribute):
                    raise ValueError(
                        f"{name} key {key!r} differs from its {attribute} "
                        f"{getattr(value, attribute)!r}"
                    )
