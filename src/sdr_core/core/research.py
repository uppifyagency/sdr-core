"""Record observations once. Apply the current profile when deciding a first contact."""

import hashlib
import json
import os
import tomllib
from collections.abc import Iterable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from sdr_core.core.codec import JsonObject, encode
from sdr_core.core.model import (
    CommandRejected,
    CrmState,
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


@dataclass(frozen=True)
class DossierPolicy:
    max_age: timedelta
    a_from: int
    b_from: int
    axes: tuple[Axis, ...]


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


def load_dossier_policy(profile_dir: Path) -> DossierPolicy:
    try:
        with (profile_dir / "dossier.toml").open("rb") as file:
            data = tomllib.load(file)
    except (OSError, ValueError, RecursionError) as error:
        raise ProfileError((Issue("dossier.toml", str(error)),)) from error
    return parse_dossier_policy(data)


def parse_dossier_policy(data: dict) -> DossierPolicy:
    _keys(data, "", {"max_age_days", "a_from", "b_from", "axes"})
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
    return DossierPolicy(timedelta(days=days), a, b, axes)


@dataclass(frozen=True)
class RecordDossier:
    prospect_id: ProspectId
    research: Research
    choices: Mapping[str, str]


def _choice_errors(policy: DossierPolicy, choices: Mapping[str, str]) -> list[str]:
    errors = [
        f"axis {axis.name!r}: no valid choice"
        for axis in policy.axes
        if choices.get(axis.name) not in axis.points
    ]
    extra = choices.keys() - {axis.name for axis in policy.axes}
    return errors + [f"unknown axis {key!r}" for key in sorted(extra)]


def admit_dossier(policy: DossierPolicy, payload: RecordDossier) -> list[str]:
    return _choice_errors(policy, payload.choices)


def record_dossier(
    crm: CrmState, payload: RecordDossier, at: datetime
) -> tuple[CrmState, JsonObject]:
    prospect = crm.prospects.get(payload.prospect_id)
    if prospect is None:
        raise CommandRejected(f"unknown prospect {payload.prospect_id!r}")
    if payload.research.notes is None:
        raise CommandRejected("research notes are required")
    dossier = Dossier(payload.research, dict(payload.choices), at)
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


def score(
    policy: DossierPolicy, registry: Registry, prospect: Prospect, dossier: Dossier
) -> ScoredDossier:
    exclusions = _choice_errors(policy, dossier.choices)
    points = 0
    for axis in policy.axes:
        choice = dossier.choices.get(axis.name)
        if choice in axis.points:
            points += axis.points[choice]
            if choice in axis.exclude:
                exclusions.append(axis.exclude[choice])
    if not _outside_source(prospect.website, dossier.research.sources):
        exclusions.append("no source outside the prospect's own site")
    segment = registry.segments.get(prospect.segment) if prospect.segment else None
    if not segment or prospect.country not in segment.countries:
        exclusions.append("country outside the segment")
    tier = Tier.C
    if not exclusions and points >= policy.b_from:
        tier = Tier.A if points >= policy.a_from else Tier.B
    return ScoredDossier(points, tier, tuple(exclusions))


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


def first_step_refusal(
    policy: DossierPolicy, registry: Registry, prospect: Prospect, now: datetime
) -> str | None:
    if not prospect.segment:
        return "no segment"
    reason = registry.closed_reason(prospect.segment) or _research_needed(
        policy, prospect.dossier, now
    )
    if reason:
        return reason
    assert prospect.dossier is not None
    result = score(policy, registry, prospect, prospect.dossier)
    if result.tier == Tier.C:
        detail = "; ".join(result.exclusions) or f"score {result.score} below B"
        return f"tier C: {detail}"
    return None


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
                "exclusions": result.exclusions,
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
