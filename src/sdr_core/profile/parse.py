"""The profile boundary: read profile.toml, validate everything, return a typed Profile."""

import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from pathlib import Path
from types import MappingProxyType
from typing import TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sdr_core.core.identity import EmailAddress
from sdr_core.profile.calendar import BusinessCalendar, SendWindow
from sdr_core.profile.holidays import NATIONAL_SETS
from sdr_core.profile.schema import (
    Agent,
    Alerts,
    Burst,
    CallLink,
    Caps,
    Company,
    Content,
    CountryCode,
    CurrencyCode,
    Deals,
    ExtraSearch,
    LanguageCode,
    Mailboxes,
    Market,
    OfferFollowUps,
    Person,
    Pricing,
    Profile,
    Report,
    Screening,
    Sequence,
)

PROFILE_FILE = "profile.toml"
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
T = TypeVar("T")


@dataclass(frozen=True)
class Issue:
    field: str  # dotted TOML path, e.g. markets[1].countries[0]
    message: str

    def __str__(self) -> str:
        return f"{self.field}: {self.message}"


class ProfileError(Exception):
    def __init__(self, issues: tuple[Issue, ...]) -> None:
        super().__init__("\n".join(map(str, issues)))
        self.issues = issues


def load_profile(path: Path) -> Profile:
    """Load a profile directory (reads profile.toml inside it) or the toml file itself."""
    file = path / PROFILE_FILE if path.is_dir() else path
    try:
        with file.open("rb") as stream:
            data = tomllib.load(stream)
    # ValueError covers TOML syntax and bad UTF-8; RecursionError, absurdly nested arrays.
    except (OSError, ValueError, RecursionError) as error:
        raise ProfileError((Issue(file.name, str(error)),)) from error
    return parse_profile(data)


# Leaf parsers turn one raw TOML value into a typed value or raise _Invalid with the message.


class _Invalid(Exception):
    pass


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _Invalid("must be a non-empty string")
    return value


def _matching(pattern: str, message: str) -> Callable[[object], str]:
    regex = re.compile(pattern)

    def parse(value: object) -> str:
        if not isinstance(value, str) or not regex.fullmatch(value):
            raise _Invalid(message)
        return value

    return parse


_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_domain = _matching(rf"{_LABEL}(?:\.{_LABEL})+", "must be a lowercase domain name")
_https_url = _matching(r"https://\S+", "must be an https:// URL")
_country_text = _matching(r"[A-Z]{2}", "must be an ISO 3166-1 alpha-2 country code, e.g. IT")
_language_text = _matching(r"[a-z]{2}", "must be an ISO 639-1 language code, e.g. en")
_currency_text = _matching(r"[A-Z]{3}", "must be an ISO 4217 currency code, e.g. EUR")
_email_text = _matching(r"[^@\s]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", "must be an email address")
_follow_ups_text = _matching("owner|agent", 'must be "owner" or "agent"')


def _country(value: object) -> CountryCode:
    return CountryCode(_country_text(value))


def _language(value: object) -> LanguageCode:
    return LanguageCode(_language_text(value))


def _currency(value: object) -> CurrencyCode:
    return CurrencyCode(_currency_text(value))


def _follow_ups(value: object) -> OfferFollowUps:
    return OfferFollowUps(_follow_ups_text(value))


def _email(value: object) -> EmailAddress:
    return EmailAddress(_email_text(value))


def _company_name(value: object) -> str:
    # Screening compares letters and digits only: a shorter entry would match almost any name.
    if sum(character.isalnum() for character in _text(value)) < 3:
        raise _Invalid("must contain at least 3 letters or digits")
    return value.strip()  # type: ignore[union-attr]


def _int(value: object, minimum: int, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise _Invalid(f"must be an integer >= {minimum}")
    if maximum is not None and value > maximum:
        raise _Invalid(f"must be an integer between {minimum} and {maximum}")
    return value


def _count(value: object) -> int:
    return _int(value, 1)


def _boolean(value: object) -> bool:
    if not isinstance(value, bool):
        raise _Invalid("must be true or false")
    return value


def _day_offset(value: object) -> int:
    return _int(value, 0)


def _minutes(value: object) -> timedelta:
    return timedelta(minutes=_int(value, 1, maximum=24 * 60))


_HH_MM = re.compile(r"([01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:[.]\d{1,6})?)?")


def _clock(value: object) -> time:
    if isinstance(value, time):
        return value
    if isinstance(value, str) and _HH_MM.fullmatch(value):
        return time.fromisoformat(value)
    raise _Invalid('must be a TOML time such as 09:00:00 or an "HH:MM" string')


def _timezone(value: object) -> ZoneInfo:
    if isinstance(value, str):
        try:
            return ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError):  # OSError: "Europe" is a folder
            pass
    raise _Invalid(f"unknown timezone {value!r}, use an IANA name such as Europe/Rome")


def _national(value: object) -> str:
    if isinstance(value, str) and value in NATIONAL_SETS:
        return value
    raise _Invalid(f"unknown national holiday set {value!r}, known: {', '.join(NATIONAL_SETS)}")


def _weekday(value: object) -> int:
    if isinstance(value, str) and value in WEEKDAYS:
        return WEEKDAYS.index(value)
    raise _Invalid(f"must be one of {', '.join(WEEKDAYS)}")


def _closure(value: object) -> tuple[int, int] | date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    if isinstance(value, str) and re.fullmatch(r"\d{2}-\d{2}", value):
        try:
            # 2001 is not a leap year, so a yearly 02-29 is rejected: it would not exist every year.
            day = date(2001, int(value[:2]), int(value[3:]))
        except ValueError:
            pass
        else:
            return (day.month, day.day)
    raise _Invalid('must be a real date, "MM-DD" every year or "YYYY-MM-DD" once')


def _money(value: object) -> Decimal:
    if isinstance(value, int | float | str) and not isinstance(value, bool):
        try:
            amount = Decimal(str(value))
        except InvalidOperation:
            pass
        else:
            if amount.is_finite() and amount >= 0:
                return amount
    raise _Invalid("must be a number >= 0")


# Readers walk the raw data and collect every issue instead of stopping at the first one.

_ABSENT = object()


@dataclass
class _Reader:
    issues: list[Issue] = field(default_factory=list)

    def fail(self, path: str, message: str) -> None:
        self.issues.append(Issue(path, message))

    def leaf(self, parse: Callable[[object], T], value: object, path: str) -> T | None:
        try:
            return parse(value)
        except _Invalid as error:
            self.fail(path, str(error))
            return None

    def table(self, value: object, path: str, keys: frozenset[str] | None) -> "_Table":
        if value is _ABSENT:
            return _Table(self, path, {}, present=False)
        if not isinstance(value, Mapping):
            self.fail(path, "must be a table")
            return _Table(self, path, {}, present=False)
        for key in value:
            if keys is not None and key not in keys:
                self.fail(f"{path}.{key}" if path else key, "unknown key")
        return _Table(self, path, value)


@dataclass
class _Table:
    """A TOML table. An absent one (missing or not a table, already reported) reads as nothing."""

    reader: _Reader
    path: str
    data: Mapping[str, object]
    present: bool = True

    def at(self, key: str) -> str:
        return f"{self.path}.{key}" if self.path else key

    def _raw(self, key: str, missing: str) -> object:
        if not self.present:
            return _ABSENT
        if key not in self.data:
            self.reader.fail(self.at(key), missing)
            return _ABSENT
        return self.data[key]

    def get(self, key: str, parse: Callable[[object], T]) -> T | None:
        value = self._raw(key, "missing required key")
        return None if value is _ABSENT else self.reader.leaf(parse, value, self.at(key))

    def items(
        self, key: str, parse: Callable[[object], T], *, non_empty: bool = False
    ) -> tuple[T, ...] | None:
        value = self._raw(key, "missing required key")
        if value is _ABSENT:
            return None
        if not isinstance(value, list):
            return self.reader.fail(self.at(key), "must be a list")
        if non_empty and not value:
            return self.reader.fail(self.at(key), "must not be empty")
        parsed = [self.reader.leaf(parse, v, f"{self.at(key)}[{i}]") for i, v in enumerate(value)]
        return None if any(p is None for p in parsed) else tuple(parsed)

    def table(self, key: str, keys: frozenset[str] | None) -> "_Table":
        return self.reader.table(self._raw(key, "missing required table"), self.at(key), keys)

    def tables(self, key: str, keys: frozenset[str]) -> tuple["_Table", ...]:
        value = self._raw(key, "missing required table")
        if value is _ABSENT:
            return ()
        if not isinstance(value, list) or not value:
            self.reader.fail(self.at(key), "must be a non-empty array of tables")
            return ()
        return tuple(
            self.reader.table(v, f"{self.at(key)}[{i}]", keys) for i, v in enumerate(value)
        )


def _build(make: Callable[..., T], **values: object) -> T | None:
    """Construct only when every value parsed; a None means its issue is already recorded."""
    return None if any(v is None for v in values.values()) else make(**values)


def _keys(*names: str) -> frozenset[str]:
    return frozenset(names)


SECTIONS = _keys(
    "company",
    "agent",
    "owner",
    "mailboxes",
    "calendar",
    "send_window",
    "reply_window",
    "web_search",
    "sequence",
    "caps",
    "burst",
    "markets",
    "call",
    "report",
    "legal_footer",
    "pricing",
    "content",
    "screening",
    "labels",
    "alerts",
    "deals",
)


def parse_profile(data: Mapping[str, object]) -> Profile:
    """Validate raw profile data (as tomllib returns it). Raises ProfileError with every issue."""
    reader = _Reader()
    root = reader.table(data, "", SECTIONS)
    t = root.table("company", _keys("name", "domain", "country", "postal_address"))
    company = _build(
        Company,
        name=t.get("name", _text),
        domain=t.get("domain", _domain),
        country=t.get("country", _country),
        postal_address=t.get("postal_address", _text),
    )
    t = root.table("agent", _keys("name", "title"))
    agent = _build(Agent, name=t.get("name", _text), title=t.get("title", _text))
    t = root.table("owner", _keys("name", "email"))
    owner = _build(Person, name=t.get("name", _text), email=t.get("email", _email))
    t = root.table("mailboxes", _keys("send", "read_only", "owner"))
    mailboxes = _build(
        Mailboxes,
        send=t.get("send", _email),
        read_only=t.items("read_only", _email),
        owner=t.get("owner", _email),
    )
    t = root.table("sequence", _keys("step_days"))
    step_days = t.items("step_days", _day_offset, non_empty=True)
    if step_days and (step_days[0] != 0 or any(a >= b for a, b in pairwise(step_days))):
        step_days = reader.fail(t.at("step_days"), "must start at 0 and be strictly increasing")
    sequence = _build(Sequence, step_days=step_days)
    t = root.table(
        "caps",
        _keys(
            "daily_ramp",
            "ramp_restart_idle_workdays",
            "per_domain_daily",
            "mailbox_freshness_minutes",
            "shared_domains",
        ),
    )
    ramp = t.items("daily_ramp", _count, non_empty=True)
    if ramp and any(a > b for a, b in pairwise(ramp)):
        ramp = reader.fail(t.at("daily_ramp"), "must be non-decreasing")
    caps = _build(
        Caps,
        daily_ramp=ramp,
        shared_domains=t.items("shared_domains", _domain) if "shared_domains" in t.data else (),
        ramp_restart_idle_workdays=t.get("ramp_restart_idle_workdays", _count),
        per_domain_daily=t.get("per_domain_daily", _count),
        mailbox_freshness=t.get("mailbox_freshness_minutes", _minutes),
    )
    t = root.table("burst", _keys("limit", "window_minutes"))
    burst = _build(Burst, limit=t.get("limit", _count), window=t.get("window_minutes", _minutes))
    t = root.table("call", _keys("url", "languages"))
    languages = t.items("languages", _language, non_empty=True)
    call = _build(
        CallLink,
        url=t.get("url", _https_url),
        languages=None if languages is None else frozenset(languages),
    )
    t = root.table("report", _keys("at", "to", "reply_target_minutes"))
    target = {}
    if "reply_target_minutes" in t.data:
        target["reply_target_minutes"] = t.get("reply_target_minutes", _count)
    report = _build(Report, at=t.get("at", _clock), to=t.get("to", _email), **target)
    t = root.table("pricing", _keys("currency", "floor", "allow_first_step"))
    pricing = _build(
        Pricing,
        currency=t.get("currency", _currency),
        floor=t.get("floor", _money),
        allow_first_step=t.get("allow_first_step", _boolean)
        if "allow_first_step" in t.data
        else False,
    )
    content = Content()
    if "content" in root.data:
        t = root.table("content", _keys("forbidden_phrases", "similarity_percent", "max_links"))
        content = _build(
            Content,
            forbidden_phrases=t.items("forbidden_phrases", _text),
            similarity_percent=t.get("similarity_percent", lambda v: _int(v, 1, 100)),
            max_links=t.get("max_links", lambda v: _int(v, 0)),
        )
    screening = Screening()
    if "screening" in root.data:
        t = root.table("screening", _keys("excluded_companies", "restricted_mail_domains"))
        screening = _build(
            Screening,
            excluded_companies=t.items("excluded_companies", _company_name)
            if "excluded_companies" in t.data
            else (),
            restricted_mail_domains=t.items("restricted_mail_domains", _domain)
            if "restricted_mail_domains" in t.data
            else (),
        )
    deals = Deals()
    if "deals" in root.data:
        t = root.table("deals", _keys("offer_follow_ups"))
        if "offer_follow_ups" in t.data:
            deals = _build(Deals, offer_follow_ups=t.get("offer_follow_ups", _follow_ups))
    calendar = _calendar(root)
    if "reply_window" in root.data:
        t = root.table("reply_window", _keys("start", "end"))
        start, end = t.get("start", _clock), t.get("end", _clock)
        if calendar and start and end:
            if start > calendar.window.start or end < calendar.window.end:
                reader.fail("reply_window", "must include the entire send window")
            calendar = replace(calendar, reply_window=SendWindow(start, end))
    language = None
    web_first = False
    extra = None
    if "web_search" in root.data:
        t = root.table("web_search", _keys("language", "web_first", "extra"))
        language = t.get("language", _language)
        if "web_first" in t.data:
            web_first = t.get("web_first", _boolean)
        if "extra" in t.data:
            x = t.table("extra", _keys("markets", "min_remaining", "daily_target", "empty_limit"))
            names = x.items("markets", _text, non_empty=True)
            extra = _build(
                ExtraSearch,
                markets=names,
                min_remaining=x.get("min_remaining", lambda v: _int(v, 50, 100))
                if "min_remaining" in x.data
                else 50,
                daily_target=x.get("daily_target", _count) if "daily_target" in x.data else 7,
                empty_limit=x.get("empty_limit", _count) if "empty_limit" in x.data else 2,
            )
    markets = _markets(root)
    if (
        extra
        and markets
        and (
            len(set(extra.markets)) != len(extra.markets)
            or set(extra.markets) - {m.name for m in markets}
        )
    ):
        reader.fail("web_search.extra.markets", "expected distinct configured markets")
    legal_footer = _legal_footer(root)
    _check_required_footers(reader, markets, legal_footer)
    alerts = _alerts(root, mailboxes)
    profile = _build(
        Profile,
        company=company,
        agent=agent,
        owner=owner,
        mailboxes=mailboxes,
        calendar=calendar,
        sequence=sequence,
        caps=caps,
        burst=burst,
        markets=markets,
        call=call,
        report=report,
        legal_footer=legal_footer,
        pricing=pricing,
        content=content,
        screening=screening,
        deals=deals,
        labels=_labels(root),
    )
    if reader.issues or profile is None:
        raise ProfileError(tuple(reader.issues))
    return replace(
        profile,
        web_search_language=language,
        web_first=web_first,
        extra_search=extra,
        alerts=alerts,
    )


_channel = _matching("mail|file", 'must be "mail" or "file"')


def _plain(address: str) -> str:
    local, _, domain = address.lower().rpartition("@")
    return local.split("+", 1)[0] + "@" + domain


def _alerts(root: _Table, mailboxes: Mailboxes | None) -> Alerts | None:
    if "alerts" not in root.data:
        return None
    t = root.table("alerts", _keys("channel", "to"))
    channel = t.get("channel", _channel)
    if channel == "file":
        if "to" in t.data:
            root.reader.fail(t.at("to"), "the file channel has no recipient")
        return Alerts(channel)
    to = t.get("to", _email)
    ours = (mailboxes.send, *mailboxes.read_only) if mailboxes else ()
    if to and _plain(to) in {_plain(box) for box in ours}:
        # The reader would take the alert for inbound mail.
        root.reader.fail(t.at("to"), "must not be a mailbox the agent reads")
        return None
    return None if channel is None or to is None else Alerts(channel, to)


def _labels(root: _Table) -> Mapping[str, Mapping[str, str]]:
    labels = {}
    table = root.reader.table(root.data.get("labels", {}), "labels", None)
    key = _matching(r"[a-z][a-z0-9_-]*", "expected a lowercase identifier")
    for dimension in table.data:
        options = table.table(dimension, None)
        root.reader.leaf(key, dimension, options.path)
        if dimension == "segment":
            root.reader.fail(options.path, "segment is assigned by the CRM")
        if options.present and not options.data:
            root.reader.fail(options.path, "must have at least one label")
        meanings = {}
        for label in options.data:
            root.reader.leaf(key, label, options.at(label))
            if meaning := options.get(label, _text):
                meanings[label] = meaning
        labels[dimension] = MappingProxyType(meanings)
    return MappingProxyType(labels)


def _calendar(root: _Table) -> BusinessCalendar | None:
    t = root.table("send_window", _keys("start", "end"))
    start, end = t.get("start", _clock), t.get("end", _clock)
    window = _build(SendWindow, start=start, end=end)
    if start is not None and end is not None and start >= end:
        window = root.reader.fail(t.at("end"), "must be after start")
    t = root.table("calendar", _keys("timezone", "workdays", "holidays"))
    tz = t.get("timezone", _timezone)
    workdays = t.items("workdays", _weekday, non_empty=True)
    if workdays and len(set(workdays)) != len(workdays):
        workdays = root.reader.fail(t.at("workdays"), "must not repeat a day")
    h = t.table("holidays", _keys("national", "closures"))
    national = h.items("national", _national)
    closures = h.items("closures", _closure)
    yearly = once = None
    if closures is not None:
        yearly = frozenset(c for c in closures if isinstance(c, tuple))
        once = frozenset(c for c in closures if isinstance(c, date))
    return _build(
        BusinessCalendar,
        tz=tz,
        workdays=None if workdays is None else frozenset(workdays),
        national=national,
        closures_yearly=yearly,
        closures_once=once,
        window=window,
    )


# Countries whose law requires a footer line in cold email, with the reason shown to the user.
REQUIRED_FOOTERS = {CountryCode("US"): "CAN-SPAM requires a postal address in every email"}


def _check_required_footers(
    reader: _Reader,
    markets: tuple[Market, ...] | None,
    footers: Mapping[CountryCode, str] | None,
) -> None:
    if markets is None or footers is None:
        return
    for i, market in enumerate(markets):
        for j, country in enumerate(market.countries):
            if country in REQUIRED_FOOTERS and country not in footers:
                reason = REQUIRED_FOOTERS[country]
                reader.fail(
                    f"markets[{i}].countries[{j}]", f"needs legal_footer.{country}: {reason}"
                )


def _markets(root: _Table) -> tuple[Market, ...] | None:
    tables = root.tables("markets", _keys("name", "countries", "prospecting_at", "regions"))
    markets = [
        _build(
            Market,
            name=t.get("name", _text),
            countries=t.items("countries", _country, non_empty=True),
            prospecting_at=t.get("prospecting_at", _clock),
            regions=t.items("regions", lambda v: _text(v).strip(), non_empty=True),
        )
        for t in tables
    ]
    seen: set[str] = set()
    for t, market in zip(tables, markets, strict=True):
        if market is not None and len(set(market.regions)) != len(market.regions):
            root.reader.fail(t.at("regions"), "duplicate region")
        if market is not None and market.name in seen:
            root.reader.fail(t.at("name"), f"duplicate market name {market.name!r}")
        elif market is not None:
            seen.add(market.name)
    if not tables or None in markets:
        return None
    return tuple(m for m in markets if m is not None)


def _legal_footer(root: _Table) -> Mapping[CountryCode, str] | None:
    t = root.table("legal_footer", None)
    if not t.present:
        return None
    footers = {
        t.reader.leaf(_country, key, t.at(key)): t.reader.leaf(_text, text, t.at(key))
        for key, text in t.data.items()
    }
    if None in footers or None in footers.values():
        return None
    return MappingProxyType(footers)
