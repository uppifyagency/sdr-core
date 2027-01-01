"""The typed company profile. Values here are already validated by parse.py: trust them."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import time, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import NewType

from sdr_core.core.identity import EmailAddress
from sdr_core.profile.calendar import BusinessCalendar

CountryCode = NewType("CountryCode", str)  # ISO 3166-1 alpha-2, uppercase
LanguageCode = NewType("LanguageCode", str)  # ISO 639-1, lowercase
CurrencyCode = NewType("CurrencyCode", str)  # ISO 4217, uppercase


@dataclass(frozen=True)
class Person:
    name: str
    email: EmailAddress


@dataclass(frozen=True)
class Agent:
    name: str
    title: str


@dataclass(frozen=True)
class Company:
    name: str
    domain: str
    country: CountryCode
    postal_address: str


@dataclass(frozen=True)
class Mailboxes:
    send: EmailAddress
    read_only: tuple[EmailAddress, ...]
    owner: EmailAddress


@dataclass(frozen=True)
class Sequence:
    step_days: tuple[int, ...]  # first is 0, strictly increasing


@dataclass(frozen=True)
class Caps:
    daily_ramp: tuple[int, ...]  # one cap per week of sending; the last one holds after
    ramp_restart_idle_workdays: int
    per_domain_daily: int
    mailbox_freshness: timedelta
    shared_domains: tuple[str, ...] = ()


@dataclass(frozen=True)
class Burst:
    limit: int
    window: timedelta


@dataclass(frozen=True)
class ExtraSearch:
    markets: tuple[str, ...]
    min_remaining: int = 50
    daily_target: int = 7
    empty_limit: int = 2


@dataclass(frozen=True)
class Market:
    name: str
    countries: tuple[CountryCode, ...]
    prospecting_at: time
    regions: tuple[str, ...]


@dataclass(frozen=True)
class CallLink:
    url: str
    languages: frozenset[LanguageCode]


@dataclass(frozen=True)
class Report:
    at: time
    to: EmailAddress
    reply_target_minutes: int | None = None


@dataclass(frozen=True)
class Alerts:
    """Where the host warns a person that the agent stopped. Mail goes from the send mailbox."""

    channel: str  # "mail" or "file"
    to: EmailAddress | None = None  # mail only


@dataclass(frozen=True)
class Pricing:
    currency: CurrencyCode
    floor: Decimal
    allow_first_step: bool = False


@dataclass(frozen=True)
class Content:
    forbidden_phrases: tuple[str, ...] = ()
    similarity_percent: int = 80
    max_links: int = 1


@dataclass(frozen=True)
class Screening:
    """Rules for candidates of an external prospect source, applied before any judgment."""

    excluded_companies: tuple[str, ...] = ()  # matched on name, site and address
    restricted_mail_domains: tuple[str, ...] = ()  # addresses there are never contacted


class OfferFollowUps(StrEnum):
    OWNER = "owner"
    AGENT = "agent"


@dataclass(frozen=True)
class Deals:
    """Who follows up an offer the owner sent. The agent never writes to a blocked recipient."""

    offer_follow_ups: OfferFollowUps = OfferFollowUps.OWNER


@dataclass(frozen=True)
class Profile:
    company: Company
    agent: Agent
    owner: Person
    mailboxes: Mailboxes
    calendar: BusinessCalendar
    sequence: Sequence
    caps: Caps
    burst: Burst
    markets: tuple[Market, ...]
    call: CallLink
    report: Report
    legal_footer: Mapping[CountryCode, str]
    pricing: Pricing
    content: Content = Content()
    screening: Screening = Screening()
    deals: Deals = Deals()
    labels: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    web_search_language: LanguageCode | None = None
    web_first: bool = False
    extra_search: ExtraSearch | None = field(default=None, metadata={"omit_empty": True})
    alerts: Alerts | None = field(default=None, metadata={"omit_empty": True})
