"""Record observations once. Apply the current profile when deciding a first contact."""

import hashlib
import json
import os
import tomllib
from collections.abc import Iterable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from sdr_core.core.codec import JsonObject, encode
from sdr_core.core.model import (
    CommandRejected,
    CrmState,
    DecisionFact,
    Dossier,
    Prospect,
    ProspectId,
    Research,
    Stage,
)
from sdr_core.core.segments import Registry
from sdr_core.profile.parse import Issue, ProfileError


class Tier(StrEnum):
    A = "A"
    B = "B"
    C = "C"


@dataclass(frozen=True)
class Axis:
    name: str
    description: str
    points: Mapping[str, int]
    exclude: Mapping[str, str]


class FirstContact(StrEnum):
    """Where a prospect stands before step 1. Only REVIEW lets a first contact be written."""

    EXCLUDED = "excluded"
    RESEARCH = "research"
    MONITOR = "monitor"
    REVIEW = "review"


class FollowUp(StrEnum):
    """Whether a started sequence may go on. Only CONTINUE lets the next step out."""

    REVIEW = "review"
    TIMING = "timing"
    CONTACT = "contact"
    CONTINUE = "continue"


class Hold(StrEnum):
    """An event that makes the next step wait for a review instead of a date."""

    REQUALIFY = "requalify"
    FAILED_ATTEMPT = "failed_attempt"
    AUTO_REPLY = "auto_reply"
    EXPERIMENT = "experiment"


Levels = Mapping[str, tuple[str, ...]]  # axis -> levels


@dataclass(frozen=True)
class FirstContactRule:
    require: Levels = field(default_factory=dict)
    monitor: Levels = field(default_factory=dict)
    # Required axes worth one targeted search when they are all that a good dossier lacks.
    search_first: tuple[str, ...] = ()
    # Levels that open step 1 only when the dossier names, among its sources, the page that
    # shows them (`levelSources`). Without that page they wait like a monitor level.
    with_source: Levels = field(default_factory=dict)


@dataclass(frozen=True)
class FollowUpRule:
    require: Levels = field(default_factory=dict)
    monitor: Levels = field(default_factory=dict)
    hold_after: tuple[Hold, ...] = ()


@dataclass(frozen=True)
class EvidencePolicy:
    checks: Mapping[str, Levels]
    reviews_per_day: int


@dataclass(frozen=True)
class OccasionRule:
    """Levels of one axis that name the day of the occasion.

    An upcoming level waits for its occasion and must name the day. A current level may name
    it. Within `window_days` of the day an occasion is current, so an upcoming level without
    the page that shows it already sells is refused, and a waiting dossier is studied again.
    """

    axis: str
    upcoming: tuple[str, ...]
    current: tuple[str, ...] = ()
    window_days: int = 90


class Resume(StrEnum):
    """Why a fresh dossier that waits for its occasion goes back to research, once."""

    OCCASION_NEAR = "occasion_near"
    OCCASION_UNDATED = "occasion_undated"


@dataclass(frozen=True)
class DossierPolicy:
    max_age: timedelta
    a_from: int
    b_from: int
    axes: tuple[Axis, ...]
    first_contact: FirstContactRule = FirstContactRule()
    # None keeps follow-ups ungated, as every profile adopted before this section existed.
    follow_up: FollowUpRule | None = None
    evidence: EvidencePolicy | None = None
    track_access: bool = False
    occasion: OccasionRule | None = None


def _invalid(field: str, message: str) -> ProfileError:
    return ProfileError((Issue(f"dossier.toml: {field}", message),))


def _keys(table: dict, path: str, allowed: set[str]) -> None:
    for key in table.keys() - allowed:
        raise _invalid(path + key, "unknown key")


def _axis(name: str, data: object) -> Axis:
    path = f"axes.{name}"
    if not name.strip() or not isinstance(data, dict):
        raise _invalid(path, "expected a named table")
    _keys(data, path + ".", {"description", "points", "exclude"})
    description = data.get("description")
    points = data.get("points")
    exclude = data.get("exclude", {})
    if not isinstance(description, str) or not description.strip():
        raise _invalid(path + ".description", "expected a description")
    if not isinstance(points, dict) or not points:
        raise _invalid(path + ".points", "expected at least one level")
    for level, value in points.items():
        if not level.strip() or type(value) is not int or value < 0:
            raise _invalid(
                f"{path}.points.{level}", "expected a level with non-negative integer points"
            )
    if not isinstance(exclude, dict):
        raise _invalid(path + ".exclude", "expected a table of exclusion reasons")
    for level, reason in exclude.items():
        if level not in points or not isinstance(reason, str) or not reason.strip():
            raise _invalid(f"{path}.exclude.{level}", "expected a known level and a reason")
    return Axis(name, description, points, exclude)


def _levels(axes: Mapping[str, Axis], data: object, path: str) -> Levels:
    if not isinstance(data, dict):
        raise _invalid(path, "expected a table of axis levels")
    for name, levels in data.items():
        axis = axes.get(name)
        if (
            axis is None
            or not isinstance(levels, list)
            or not levels
            or any(not isinstance(level, str) or level not in axis.points for level in levels)
            or len(set(levels)) != len(levels)
        ):
            raise _invalid(f"{path}.{name}", "expected a known axis and a list of its levels")
    return {name: tuple(levels) for name, levels in data.items()}


def _gate(axes: Mapping[str, Axis], data: object, path: str, extra: frozenset[str] = frozenset()):
    """Levels that open the step and levels that mean wait. The two never overlap."""
    if not isinstance(data, dict):
        raise _invalid(path, "expected a table")
    _keys(data, path + ".", {"require", "monitor", *extra})
    require = _levels(axes, data.get("require", {}), path + ".require")
    monitor = _levels(axes, data.get("monitor", {}), path + ".monitor")
    for name, levels in require.items():
        blocked = sorted(set(levels) & (axes[name].exclude.keys() | set(monitor.get(name, ()))))
        if blocked:
            raise _invalid(
                f"{path}.require.{name}", f"level {blocked[0]!r} is also an exclusion or a monitor"
            )
    return require, monitor


def _open(axis: Axis, *gates: tuple[Levels, Levels]) -> set[str]:
    """Levels of the axis that every given gate lets through."""
    levels = set(axis.points) - axis.exclude.keys()
    for require, monitor in gates:
        levels &= set(require.get(axis.name, axis.points))
        levels -= set(monitor.get(axis.name, ()))
    return levels


def _check_reachable(policy: DossierPolicy) -> None:
    """Refuse rules under which no dossier could open a step."""
    first = (policy.first_contact.require, policy.first_contact.monitor)
    best = 0
    for axis in policy.axes:
        levels = _open(axis, first)
        if not levels:
            raise _invalid(f"first_contact.{axis.name}", "no level can open a first contact")
        best += max(axis.points[level] for level in levels)
        rule = policy.follow_up
        if rule and not _open(axis, first, (rule.require, rule.monitor)):
            raise _invalid(
                f"follow_up.{axis.name}", "no level opens a first contact and its follow-ups"
            )
    if best < policy.b_from:
        raise _invalid("first_contact.require", f"the best total is {best}, below b_from")


def _first_contact(axes: Mapping[str, Axis], data: object) -> FirstContactRule:
    extra = frozenset({"search_first", "with_source"})
    require, monitor = _gate(axes, data, "first_contact", extra)
    assert isinstance(data, dict)
    proven = _levels(axes, data.get("with_source", {}), "first_contact.with_source")
    for name, levels in proven.items():
        allowed = set(require.get(name, axes[name].points)) - set(monitor.get(name, ()))
        if not set(levels) <= allowed - axes[name].exclude.keys():
            raise _invalid(
                f"first_contact.with_source.{name}",
                "expected levels that are required or free, never an exclusion or a monitor",
            )
    names = data.get("search_first", [])
    if (
        not isinstance(names, list)
        or any(not isinstance(name, str) or name not in require for name in names)
        or len(set(names)) != len(names)
    ):
        raise _invalid("first_contact.search_first", "expected a list of axes under require")
    return FirstContactRule(require, monitor, tuple(names), proven)


def _follow_up(axes: Mapping[str, Axis], data: object) -> FollowUpRule:
    require, monitor = _gate(axes, data, "follow_up", frozenset({"hold_after"}))
    assert isinstance(data, dict)
    events = data.get("hold_after", [])
    allowed = {Hold.FAILED_ATTEMPT.value, Hold.AUTO_REPLY.value}
    if (
        not isinstance(events, list)
        or any(not isinstance(event, str) or event not in allowed for event in events)
        or len(set(events)) != len(events)
    ):
        raise _invalid("follow_up.hold_after", f"expected a list from {sorted(allowed)}")
    return FollowUpRule(require, monitor, tuple(Hold(event) for event in events))


def _occasion(axes: Mapping[str, Axis], data: object) -> OccasionRule:
    if not isinstance(data, dict):
        raise _invalid("occasion", "expected a table")
    _keys(data, "occasion.", {"axis", "upcoming", "current", "window_days"})
    name = data.get("axis")
    axis = axes.get(name) if isinstance(name, str) else None
    if axis is None:
        raise _invalid("occasion.axis", "expected a known axis")
    found = {}
    for key in ("upcoming", "current"):
        levels = data.get(key, [])
        if (
            not isinstance(levels, list)
            or (key == "upcoming" and not levels)
            or any(level not in axis.points or level in axis.exclude for level in levels)
            or len(set(levels)) != len(levels)
            or (key == "current" and set(levels) & set(found["upcoming"]))
        ):
            raise _invalid(
                f"occasion.{key}", "expected distinct levels of the axis, never an exclusion"
            )
        found[key] = tuple(levels)
    days = data.get("window_days", 90)
    if type(days) is not int or not 1 <= days <= 365:
        raise _invalid("occasion.window_days", "expected an integer from 1 to 365")
    return OccasionRule(axis.name, found["upcoming"], found["current"], days)


def load_dossier_policy(profile_dir: Path) -> DossierPolicy:
    try:
        with (profile_dir / "dossier.toml").open("rb") as file:
            data = tomllib.load(file)
    except (OSError, ValueError, RecursionError) as error:
        raise ProfileError((Issue("dossier.toml", str(error)),)) from error
    return parse_dossier_policy(data)


def parse_dossier_policy(data: dict) -> DossierPolicy:
    _keys(
        data,
        "",
        {
            "max_age_days",
            "a_from",
            "b_from",
            "axes",
            "first_contact",
            "follow_up",
            "decision_evidence",
            "track_access",
            "occasion",
        },
    )
    days, a, b = (data.get(key) for key in ("max_age_days", "a_from", "b_from"))
    if type(days) is not int or not 1 <= days <= 365:
        raise _invalid("max_age_days", "expected an integer from 1 to 365")
    if type(a) is not int or type(b) is not int or not 0 < b < a <= 10:
        raise _invalid("thresholds", "expected integers 0 < b_from < a_from <= 10")
    tables = data.get("axes")
    if not isinstance(tables, dict) or not tables:
        raise _invalid("axes", "expected at least one axis")
    axes = tuple(_axis(name, table) for name, table in tables.items())
    if sum(max(axis.points.values()) for axis in axes) != 10:
        raise _invalid("axes", "maximum points must sum to 10")
    named = {axis.name: axis for axis in axes}
    first = _first_contact(named, data.get("first_contact", {}))
    follow = _follow_up(named, data["follow_up"]) if "follow_up" in data else None
    evidence = None
    if "decision_evidence" in data:
        table = data["decision_evidence"]
        if not isinstance(table, dict):
            raise _invalid("decision_evidence", "expected a table")
        _keys(table, "decision_evidence.", {"checks", "reviews_per_day"})
        limit = table.get("reviews_per_day", 60)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise _invalid("decision_evidence.reviews_per_day", "expected 1 to 1000")
        checks = table.get("checks")
        if (
            not isinstance(checks, dict)
            or not 2 <= len(checks) <= 30
            or any(not k.strip() for k in checks)
        ):
            raise _invalid("decision_evidence.checks", "expected 2 to 30 named checks")
        evidence = EvidencePolicy(
            {
                key: _levels(named, value, f"decision_evidence.checks.{key}")
                for key, value in checks.items()
            },
            limit,
        )
    track = data.get("track_access", False)
    if type(track) is not bool or (
        track and not {"generic", "decision_maker"}.issubset(first.require.get("access", ()))
    ):
        raise _invalid("track_access", "expected a boolean and both access levels when enabled")
    occasion = _occasion(named, data["occasion"]) if "occasion" in data else None
    policy = DossierPolicy(
        timedelta(days=days), a, b, axes, first, follow, evidence, track, occasion
    )
    _check_reachable(policy)
    return policy


@dataclass(frozen=True)
class RecordDossier:
    prospect_id: ProspectId
    research: Research
    choices: Mapping[str, str]
    evidence: Mapping[str, DecisionFact] = field(default_factory=dict)
    # axis -> the page among the sources that shows a level under first_contact.with_source
    level_sources: Mapping[str, str] = field(default_factory=dict, metadata={"omit_empty": True})
    occasion_date: date | None = field(default=None, metadata={"omit_empty": True})
    # A verified reason to wait, found by this study: the company is parked with its dossier.
    park_reason: str = field(default="", metadata={"omit_empty": True})


def _choice_errors(policy: DossierPolicy, choices: Mapping[str, str]) -> list[str]:
    errors = [
        f"axis {axis.name!r}: no valid choice"
        for axis in policy.axes
        if choices.get(axis.name) not in axis.points
    ]
    extra = choices.keys() - {axis.name for axis in policy.axes}
    return errors + [f"unknown axis {key!r}" for key in sorted(extra)]


def _occasion_errors(policy: DossierPolicy, payload: RecordDossier, today: date) -> list[str]:
    rule, day = policy.occasion, payload.occasion_date
    if rule is None:
        return ["occasionDate: the profile names no occasion, leave it out"] if day else []
    level = payload.choices.get(rule.axis)
    if day is None:
        if level not in rule.upcoming:
            return []
        return [
            f"occasionDate: {rule.axis} {level} needs the day of the occasion, YYYY-MM-DD. "
            "If you know only the period, use its first likely day"
        ]
    if level not in (*rule.upcoming, *rule.current):
        return [f"occasionDate: {rule.axis} {level} names no occasion, leave occasionDate out"]
    if day < today:
        return [
            f"occasionDate {day.isoformat()} has passed: record the next occasion "
            "(edition, season, opening) or another level"
        ]
    if (
        level in rule.upcoming
        and rule.axis not in payload.level_sources
        and (day - today).days <= rule.window_days
    ):
        return [
            f"occasionDate is {(day - today).days} days away, within {rule.window_days}: "
            f"the occasion is current, choose {rule.axis} {' or '.join(rule.current) or 'again'}"
        ]
    return []


def admit_dossier(policy: DossierPolicy, payload: RecordDossier, today: date) -> list[str]:
    errors = _choice_errors(policy, payload.choices)
    for axis, page in payload.level_sources.items():
        if payload.choices.get(axis) not in policy.first_contact.with_source.get(axis, ()):
            errors.append(f"levelSources.{axis}: only for a level under first_contact.with_source")
        elif page not in payload.research.sources:
            errors.append(f"levelSources.{axis}: the page must be one of the sources")
    return errors + _occasion_errors(policy, payload, today)


def record_dossier(
    crm: CrmState, payload: RecordDossier, at: datetime
) -> tuple[CrmState, JsonObject]:
    prospect = crm.prospects.get(payload.prospect_id)
    if prospect is None:
        raise CommandRejected(f"unknown prospect {payload.prospect_id!r}")
    if payload.research.notes is None:
        raise CommandRejected("research notes are required")
    from sdr_core.core import evidence

    dossier = Dossier(
        payload.research,
        dict(payload.choices),
        at,
        dict(payload.evidence),
        level_sources=dict(payload.level_sources),
        occasion_date=payload.occasion_date,
    )
    if prospect.dossier_reviews and at <= prospect.dossier_reviews[-1].at:
        raise CommandRejected("dossier must follow the latest review")
    if crm.operations and crm.operations.dossier.evidence:
        dossier = replace(dossier, identity=evidence.identity(prospect))
        evidence.check_replacement(crm, prospect, dossier)
    elif payload.evidence:
        raise CommandRejected("decision evidence requires a configured policy")
    if (
        crm.operations
        and crm.operations.dossier.track_access
        and payload.choices.get("access") == "generic"
    ):
        dossier = replace(dossier, identity=evidence.identity(prospect))
    prospects = {**crm.prospects, prospect.id: replace(prospect, dossier=dossier)}
    return replace(crm, prospects=prospects), {
        "prospectId": str(prospect.id),
        "researchedAt": at.isoformat(),
    }


@dataclass(frozen=True)
class ScoredDossier:
    score: int
    tier: Tier
    exclusions: tuple[str, ...]
    # Axes with no valid choice. A check nobody made is not a check that found nothing.
    unchecked: tuple[str, ...] = ()


def _host(url: str) -> str:
    parsed = urlsplit(url if "://" in url else "//" + url)
    return (parsed.hostname or "").rstrip(".").removeprefix("www.")


def _outside_source(website: str | None, sources: tuple[str, ...]) -> bool:
    if not website:
        return bool(sources)
    try:
        site = _host(website)
    except ValueError:
        return False
    return bool(site) and any(
        host != site and not host.endswith("." + site) for host in map(_host, sources)
    )


def _axes(policy: DossierPolicy, choices: Mapping[str, str]) -> tuple[int, list[str]]:
    """Points and exclusions that the chosen levels carry on their own."""
    points, exclusions = 0, []
    for axis in policy.axes:
        choice = choices.get(axis.name)
        if choice in axis.points:
            points += axis.points[choice]
            if choice in axis.exclude:
                exclusions.append(axis.exclude[choice])
    return points, exclusions


def score(
    policy: DossierPolicy, registry: Registry, prospect: Prospect, dossier: Dossier
) -> ScoredDossier:
    unchecked = _choice_errors(policy, dossier.choices)
    points, exclusions = _axes(policy, dossier.choices)
    if not _outside_source(prospect.website, dossier.research.sources):
        exclusions.append("no source outside the prospect's own site")
    segment = registry.segments.get(prospect.segment) if prospect.segment else None
    if not segment or prospect.country not in segment.countries:
        exclusions.append("country outside the segment")
    tier = Tier.C
    if not exclusions and not unchecked and points >= policy.b_from:
        tier = Tier.A if points >= policy.a_from else Tier.B
    return ScoredDossier(points, tier, tuple(exclusions), tuple(unchecked))


def _research_needed(policy: DossierPolicy, dossier: Dossier | None, now: datetime) -> str | None:
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if not dossier or not dossier.research.notes:
        return "not researched: research the account first"
    if dossier.at.utcoffset() is None:
        return "research timestamp lacks a timezone: research it again"
    age = now.astimezone(UTC) - dossier.at.astimezone(UTC)
    if age < timedelta(0):
        return "research is dated in the future: research it again"
    if age >= policy.max_age:
        limit = policy.max_age.days
        return f"research is {age.days} days old, the limit is {limit}: research it again"
    return None


def fresh(policy: DossierPolicy, dossier: Dossier | None, now: datetime) -> bool:
    return _research_needed(policy, dossier, now) is None


@dataclass(frozen=True)
class FirstContactDecision:
    outcome: FirstContact
    reason: str | None = None  # None only for REVIEW
    search: tuple[str, ...] = ()  # axes that alone keep this dossier from qualifying
    refresh_contact: bool = False


def _off(levels: Levels, choices: Mapping[str, str], inside: bool) -> str:
    """Name the axes whose choice is inside the listed levels, or outside them."""
    return ", ".join(
        f"{axis} is {choices.get(axis)}"
        for axis, listed in levels.items()
        if (choices.get(axis) in listed) is inside
    )


def _unshown(rule: FirstContactRule, dossier: Dossier) -> str:
    """Name the levels under `with_source` that the dossier chose without their page."""
    return ", ".join(
        f"{axis} is {dossier.choices.get(axis)}"
        for axis, levels in rule.with_source.items()
        if dossier.choices.get(axis) in levels
        and dossier.level_sources.get(axis) not in dossier.research.sources
    )


def first_contact(
    policy: DossierPolicy, registry: Registry, prospect: Prospect, now: datetime
) -> FirstContactDecision:
    """Decide from the current policy. A total above the threshold is necessary, never enough."""
    if not prospect.segment:
        return FirstContactDecision(FirstContact.EXCLUDED, "no segment")
    if reason := registry.closed_reason(prospect.segment):
        return FirstContactDecision(FirstContact.EXCLUDED, reason)
    if reason := _research_needed(policy, prospect.dossier, now):
        return FirstContactDecision(FirstContact.RESEARCH, reason)
    assert prospect.dossier is not None
    from sdr_core.core import evidence

    if prospect.current_review:
        return FirstContactDecision(FirstContact.RESEARCH, "a review requires a new dossier")
    if policy.evidence and not evidence.supported(policy.evidence, prospect):
        return FirstContactDecision(FirstContact.RESEARCH, "decision evidence required")
    choices = prospect.dossier.choices
    result = score(policy, registry, prospect, prospect.dossier)
    if result.exclusions:
        return FirstContactDecision(
            FirstContact.EXCLUDED, "tier C: " + "; ".join(result.exclusions)
        )
    if result.unchecked:
        return FirstContactDecision(FirstContact.RESEARCH, "tier C: " + "; ".join(result.unchecked))
    if waiting := _off(policy.first_contact.monitor, choices, inside=True):
        return FirstContactDecision(FirstContact.MONITOR, f"monitor: {waiting}")
    if unshown := _unshown(policy.first_contact, prospect.dossier):
        return FirstContactDecision(
            FirstContact.MONITOR, f"monitor: {unshown} without a source that shows it"
        )
    if result.tier == Tier.C:
        return FirstContactDecision(FirstContact.RESEARCH, f"tier C: score {result.score} below B")
    if missing := _off(policy.first_contact.require, choices, inside=False):
        rule = policy.first_contact
        gaps = tuple(a for a, listed in rule.require.items() if choices.get(a) not in listed)
        search = gaps if set(gaps) <= set(rule.search_first) else ()
        return FirstContactDecision(
            FirstContact.RESEARCH, f"required level missing: {missing}", search
        )
    if policy.track_access and choices.get("access") == "generic":
        from sdr_core.core.candidates import site_host

        host = (
            site_host(prospect.website)
            if prospect.website
            else prospect.contacts[0].email.rsplit("@", 1)[1]
        )
        pages = [site_host(url) for url in prospect.dossier.research.sources]
        if (
            prospect.dossier.identity != evidence.identity(prospect)
            or not host
            or not any(page and (page == host or page.endswith("." + host)) for page in pages)
        ):
            return FirstContactDecision(
                FirstContact.RESEARCH,
                "verify the published mailbox on the company site",
                refresh_contact=True,
            )
    return FirstContactDecision(FirstContact.REVIEW)


def resume(
    policy: DossierPolicy, registry: Registry, prospect: Prospect, today: date
) -> Resume | None:
    """Why a fresh A or B dossier that waits for its occasion needs a new study, if it does.

    The new dossier ends it: near the day an upcoming level is refused without its page, and
    an upcoming level always names the day.
    """
    rule, dossier = policy.occasion, prospect.dossier
    if (
        rule is None
        or dossier is None
        or dossier.choices.get(rule.axis) not in rule.upcoming
        or rule.axis in dossier.level_sources
        or score(policy, registry, prospect, dossier).tier == Tier.C
    ):
        return None
    if dossier.occasion_date is None:
        return Resume.OCCASION_UNDATED
    if today >= dossier.occasion_date - timedelta(days=rule.window_days):
        return Resume.OCCASION_NEAR
    return None


def window_opens(policy: DossierPolicy, dossier: Dossier | None) -> date | None:
    """The day a dossier that waits for its dated occasion is studied again."""
    rule = policy.occasion
    if (
        rule is None
        or dossier is None
        or dossier.occasion_date is None
        or dossier.choices.get(rule.axis) not in rule.upcoming
        or rule.axis in dossier.level_sources
    ):
        return None
    return dossier.occasion_date - timedelta(days=rule.window_days)


def first_step_refusal(
    policy: DossierPolicy, registry: Registry, prospect: Prospect, now: datetime
) -> str | None:
    return first_contact(policy, registry, prospect, now).reason


def follow_up(policy: DossierPolicy, prospect: Prospect) -> FollowUp:
    """Judge continuity from the dossier alone: no threshold, age, segment or country."""
    rule = policy.follow_up
    if rule is None:
        return FollowUp.CONTINUE
    dossier = prospect.dossier
    if not dossier or not dossier.research.notes:
        return FollowUp.REVIEW
    if _choice_errors(policy, dossier.choices) or _axes(policy, dossier.choices)[1]:
        return FollowUp.REVIEW
    if _off(rule.monitor, dossier.choices, inside=True):
        return FollowUp.TIMING
    if _off(rule.require, dossier.choices, inside=False):
        return FollowUp.CONTACT
    return FollowUp.CONTINUE


def lifts_hold(policy: DossierPolicy, dossier: Dossier | None, reason: StrEnum, now: datetime):
    """Whether new research can lift this hold today.

    A hold after an event waits for any later dossier. A hold judged from the dossier itself
    waits until that dossier is missing or expired, or the same study would repeat every day.
    """
    after_event = reason in (Hold.FAILED_ATTEMPT, Hold.AUTO_REPLY)
    return after_event or _research_needed(policy, dossier, now) is not None


def to_research(policy: DossierPolicy, crm: CrmState, now: datetime) -> tuple[ProspectId, ...]:
    pending = sorted(crm.prospects.values(), key=lambda p: (p.created_at, p.id))
    return tuple(
        p.id
        for p in pending
        if p.stage == Stage.TO_CONTACT and _research_needed(policy, p.dossier, now)
    )


def _json(data: object) -> bytes:
    return (
        json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    ).encode()


def _publish(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as cleanup:
        with NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            cleanup.callback(temporary.unlink, missing_ok=True)
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)


def archive(root: Path, entries: Iterable[tuple[Prospect, ScoredDossier]]) -> Path:
    """Publish a snapshot index last, keeping previous dossier versions available by hash."""
    rows = []
    for prospect, result in sorted(entries, key=lambda pair: pair[0].id):
        if prospect.dossier is None:
            continue
        identity = {"id": prospect.id, "name": prospect.name, "segment": prospect.segment}
        rating = {"score": result.score, "tier": result.tier}
        content = _json(
            {
                "prospect": {**identity, "website": prospect.website, "country": prospect.country},
                "dossier": encode(prospect.dossier),
                **rating,
                "exclusions": (*result.unchecked, *result.exclusions),
            }
        )
        digest = hashlib.sha256(content).hexdigest()
        relative = Path(prospect.id) / f"{digest}.json"
        path = root / relative
        if not path.exists() or path.read_bytes() != content:
            _publish(path, content)
        rows.append({**identity, **rating, "file": relative.as_posix(), "sha256": digest})
    index = root / "index.json"
    _publish(index, _json({"version": 1, "dossiers": rows}))
    return index
