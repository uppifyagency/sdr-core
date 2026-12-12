"""The segment registry: who the agent prospects, with which quota, and which proofs it may cite.

`load_registry` is the boundary: it reads `segments/*.json` and `proofs.json` from a profile
directory, collects every issue and raises ProfileError. `pick` and `allocate` are pure.
"""

import json
import math
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from enum import StrEnum
from fractions import Fraction
from pathlib import Path
from typing import TypeVar

from sdr_core.core.model import SegmentId
from sdr_core.profile.parse import Issue, ProfileError
from sdr_core.profile.schema import CountryCode, LanguageCode, Profile

T = TypeVar("T")


class SegmentStatus(StrEnum):
    ACTIVE = "active"
    PILOT = "pilot"  # open, but capped at ceil(quota * daily cap) per day
    OFF = "off"  # gets no first contact; may be incomplete


OPEN = frozenset({SegmentStatus.ACTIVE, SegmentStatus.PILOT})


@dataclass(frozen=True)
class Segment:
    id: SegmentId
    name: str
    description: str
    status: SegmentStatus
    quota: Decimal  # share of first contacts among open segments, 0..1
    countries: tuple[CountryCode, ...]
    languages: tuple[LanguageCode, ...]
    service: str
    roles: tuple[str, ...]
    signals: tuple[str, ...]
    sources: tuple[str, ...]
    disqualifiers: tuple[str, ...]
    proofs: tuple[str, ...]  # proof ids in proofs.json
    problem: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class Proof:
    id: str
    title: str
    url: str
    for_: str  # JSON key "for": who this proof speaks to
    result: str
    excluded_for: tuple[SegmentId, ...] = ()  # segments that must never cite it


@dataclass(frozen=True)
class Registry:
    segments: Mapping[SegmentId, Segment]
    proofs: Mapping[str, Proof]

    def open_ids(self) -> tuple[SegmentId, ...]:
        return tuple(sorted(key for key, s in self.segments.items() if s.status in OPEN))

    def closed_reason(self, segment_id: SegmentId) -> str | None:
        segment = self.segments.get(segment_id)
        if segment is None:
            return f"segment {segment_id!r} is not in the registry"
        return None if segment.status in OPEN else f"segment {segment_id!r} is off"


def pick(
    registry: Registry,
    served: Mapping[SegmentId, int],
    candidates: Collection[SegmentId],
    cap: int,
) -> SegmentId | None:
    """The open candidate furthest behind its quota, or None when no candidate may take the slot.

    `served` counts the slots each segment already has, including the ones given this round;
    `candidates` are the segments that still have prospects; `cap` is the day's cap, and a
    pilot never takes more than ceil(quota * cap) of it.

    Quotas are normalized among the contenders. A segment is behind by
    quota / total * (given + 1) - served, computed exactly with fractions. Ties go to the higher
    quota, then to the lower id: with quotas 0.5 / 0.5 and 3 slots, the alphabetically first
    segment gets 2 and the other 1.
    """
    contenders = [
        segment
        for key in set(candidates)
        if (segment := registry.segments.get(key)) is not None
        and segment.status in OPEN
        and not (
            segment.status is SegmentStatus.PILOT
            and served.get(key, 0) >= math.ceil(Fraction(segment.quota) * cap)
        )
    ]
    if not contenders:
        return None
    total = sum(Fraction(segment.quota) for segment in contenders)
    given = sum(served.get(segment.id, 0) for segment in contenders)

    def rank(segment: Segment) -> tuple[Fraction, Decimal, str]:
        behind = Fraction(segment.quota) / total * (given + 1) - served.get(segment.id, 0)
        return (-behind, segment.quota.copy_negate(), segment.id)

    return min(contenders, key=rank).id


def allocate(
    registry: Registry,
    slots: int,
    candidates: Collection[SegmentId],
    cap: int | None = None,
) -> dict[SegmentId, int]:
    """Hand out `slots` one at a time with `pick`, stopping early when no segment may take one."""
    served: dict[SegmentId, int] = {}
    for _ in range(slots):
        chosen = pick(registry, served, candidates, slots if cap is None else cap)
        if chosen is None:
            break
        served[chosen] = served.get(chosen, 0) + 1
    return served


# The boundary. Leaf parsers raise _Invalid with the message; _Object records it as an Issue.

SEGMENTS_DIR = "segments"
PROOFS_FILE = "proofs.json"
SEGMENT_REQUIRED = frozenset(
    {
        "id",
        "name",
        "description",
        "status",
        "quota",
        "countries",
        "languages",
        "service",
        "roles",
        "signals",
        "sources",
        "disqualifiers",
        "proofs",
    }
)
SEGMENT_OPTIONAL = frozenset({"problem", "note"})
PROOF_REQUIRED = frozenset({"id", "title", "url", "for", "result"})
PROOF_OPTIONAL = frozenset({"excluded_for"})
# Fields an open segment may not leave empty: an open segment without them cannot be prospected.
COMPLETE = ("countries", "languages", "service", "roles", "signals", "proofs")
SEGMENT_ID = re.compile(r"[a-z0-9-]{2,30}")


class _Invalid(Exception):
    pass


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _Invalid("must be a non-empty string")
    return value


def _string(value: object) -> str:
    if not isinstance(value, str):
        raise _Invalid("must be a string")
    return value


def _texts(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise _Invalid("must be a list of non-empty strings")
    if len(set(value)) != len(value):
        raise _Invalid("must not repeat an item")
    return tuple(value)


def _codes(pattern: str, example: str) -> Callable[[object], tuple[str, ...]]:
    regex = re.compile(pattern)

    def parse(value: object) -> tuple[str, ...]:
        items = _texts(value)
        bad = [item for item in items if not regex.fullmatch(item)]
        if bad:
            raise _Invalid(f"{bad[0]!r} is not a code like {example}")
        return items

    return parse


MAX_QUOTA_PLACES = 100


def _quota(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | Decimal):
        raise _Invalid("must be a number between 0 and 1")
    quota = Decimal(value)
    if not quota.is_finite() or not 0 <= quota <= 1:
        raise _Invalid("must be a number between 0 and 1")
    if quota.as_tuple().exponent < -MAX_QUOTA_PLACES:
        raise _Invalid(f"quota exceeds {MAX_QUOTA_PLACES} decimal places")
    return quota


def _status(value: object) -> SegmentStatus:
    try:
        return SegmentStatus(value)
    except ValueError:
        raise _Invalid(f"must be one of {', '.join(SegmentStatus)}") from None


def _https(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"https://[^\s/]+\.\S+", value):
        raise _Invalid("must be an https:// URL")
    return value


def _segment_ids(value: object) -> tuple[SegmentId, ...]:
    return tuple(SegmentId(item) for item in _codes(SEGMENT_ID.pattern, "restaurants")(value))


@dataclass
class _Object:
    """One JSON object of a registry file; every problem lands in `issues` as `<where>: <key>`."""

    where: str
    data: Mapping[str, object]
    issues: list[Issue]

    def fail(self, key: str, message: str) -> None:
        self.issues.append(Issue(f"{self.where}: {key}", message))

    def get(self, key: str, parse: Callable[[object], T]) -> T | None:
        if key not in self.data:
            return None  # reported by _object as a missing key
        try:
            return parse(self.data[key])
        except _Invalid as error:
            self.fail(key, str(error))
            return None


def _object(
    where: str,
    value: object,
    required: frozenset[str],
    optional: frozenset[str],
    issues: list[Issue],
) -> _Object | None:
    if not isinstance(value, dict):
        issues.append(Issue(where, "must be a JSON object"))
        return None
    found = _Object(where, value, issues)
    for key in sorted(set(value) - required - optional):
        found.fail(key, "unknown key")
    for key in sorted(required - set(value)):
        found.fail(key, "missing required key")
    return found


def _read_json(path: Path | str, where: str, issues: list[Issue]) -> object:
    try:
        text = path.read_text(encoding="utf-8") if isinstance(path, Path) else path
        data = json.loads(text, parse_float=Decimal)
        if data is None:
            raise ValueError("unexpected null")
        return data
    # ValueError: bad JSON or bad UTF-8. RecursionError: absurdly nested JSON.
    except (OSError, ValueError, RecursionError, InvalidOperation) as error:
        issues.append(Issue(where, f"cannot read: {error}"))
        return None


def _parse_segment(path: Path, source: Path | str, issues: list[Issue]) -> Segment | None:
    where = f"{SEGMENTS_DIR}/{path.name}"
    raw = _read_json(source, where, issues)
    if raw is None:
        return None
    obj = _object(where, raw, SEGMENT_REQUIRED, SEGMENT_OPTIONAL, issues)
    if obj is None:
        return None
    before = len(issues)
    if not SEGMENT_ID.fullmatch(path.stem) or obj.data.get("id") != path.stem:
        obj.fail("id", "must equal the file name: 2-30 lowercase letters, digits or hyphens")
    values = {
        "name": obj.get("name", _text),
        "description": obj.get("description", _text),
        "status": obj.get("status", _status),
        "quota": obj.get("quota", _quota),
        "countries": obj.get("countries", _codes(r"[A-Z]{2}", "IT")),
        "languages": obj.get("languages", _codes(r"[a-z]{2}", "en")),
        "service": obj.get("service", _string),
        "roles": obj.get("roles", _texts),
        "signals": obj.get("signals", _texts),
        "sources": obj.get("sources", _texts),
        "disqualifiers": obj.get("disqualifiers", _texts),
        "proofs": obj.get("proofs", _texts),
    }
    optional = {key: obj.get(key, _text) for key in SEGMENT_OPTIONAL}
    if len(issues) > before or any(value is None for value in values.values()):
        return None
    segment = Segment(id=SegmentId(path.stem), **values, **optional)  # type: ignore[arg-type]
    if segment.status in OPEN:
        if segment.quota <= 0:
            obj.fail("quota", f"must be above 0 for a {segment.status} segment (or set it off)")
        for key in COMPLETE:
            value = getattr(segment, key)
            if not (value.strip() if isinstance(value, str) else value):
                obj.fail(key, f"must not be empty for a {segment.status} segment (or set it off)")
    return None if len(issues) > before else segment


def _parse_proofs(path: Path | str, segment_ids: set[str], issues: list[Issue]) -> dict[str, Proof]:
    raw = _read_json(path, PROOFS_FILE, issues)
    if raw is None:
        return {}
    if not isinstance(raw, list):
        issues.append(Issue(PROOFS_FILE, "must be a JSON array of proofs"))
        return {}
    proofs: dict[str, Proof] = {}
    for i, value in enumerate(raw):
        obj = _object(f"{PROOFS_FILE}: [{i}]", value, PROOF_REQUIRED, PROOF_OPTIONAL, issues)
        if obj is None:
            continue
        values = {
            "id": obj.get("id", _text),
            "title": obj.get("title", _text),
            "url": obj.get("url", _https),
            "for_": obj.get("for", _text),
            "result": obj.get("result", _text),
        }
        excluded = obj.get("excluded_for", _segment_ids) if "excluded_for" in obj.data else ()
        for name in excluded or ():
            if name not in segment_ids:
                obj.fail("excluded_for", f"unknown segment {name!r}: no {SEGMENTS_DIR}/{name}.json")
        if values["id"] in proofs:
            obj.fail("id", f"duplicate proof id {values['id']!r}")
        elif None not in values.values() and excluded is not None:
            proofs[values["id"]] = Proof(**values, excluded_for=excluded)  # type: ignore[arg-type]
    return proofs


def load_registry(profile_dir: Path, profile: Profile) -> Registry:
    """Read and check the registry of a profile directory. Raises ProfileError with every issue."""
    paths = sorted((profile_dir / SEGMENTS_DIR).glob("*.json"))
    return parse_registry(profile, {p: p for p in paths}, profile_dir / PROOFS_FILE)


def parse_registry(
    profile: Profile, paths: Mapping[Path, Path | str], proof_source: Path | str
) -> Registry:
    """Validate either files on disk or the same documents captured in a command."""
    issues: list[Issue] = []
    if not paths:
        issues.append(Issue(f"{SEGMENTS_DIR}/", "no segment file found"))
    parsed = [_parse_segment(path, source, issues) for path, source in paths.items()]
    segments = {s.id: s for s in parsed if s is not None}
    proofs = _parse_proofs(proof_source, {path.stem for path in paths}, issues)
    markets = {country for market in profile.markets for country in market.countries}
    for segment in segments.values():
        where = f"{SEGMENTS_DIR}/{segment.id}.json"
        for country in segment.countries:
            if country not in markets:
                issues.append(Issue(f"{where}: countries", f"{country} is in no market"))
        for proof_id in segment.proofs:
            proof = proofs.get(proof_id)
            if proof is None:
                issues.append(Issue(f"{where}: proofs", f"{proof_id!r} is not in {PROOFS_FILE}"))
            elif segment.id in proof.excluded_for:
                issues.append(
                    Issue(f"{where}: proofs", f"{proof_id!r} is excluded for this segment")
                )
    if len(segments) == len(paths) and paths:
        _check_quotas(segments, issues)
    if issues:
        raise ProfileError(tuple(issues))
    return Registry(segments, proofs)


def _check_quotas(segments: Mapping[SegmentId, Segment], issues: list[Issue]) -> None:
    open_segments = sorted((s for s in segments.values() if s.status in OPEN), key=lambda s: s.id)
    if not open_segments:
        issues.append(Issue(f"{SEGMENTS_DIR}/: status", "no segment is active or pilot"))
        return
    with localcontext() as context:
        context.prec = MAX_QUOTA_PLACES + len(str(len(open_segments)))
        total = sum(s.quota for s in open_segments)
    if total != 1:
        shares = ", ".join(f"{s.id} {s.quota}" for s in open_segments)
        issues.append(
            Issue(
                f"{SEGMENTS_DIR}/: quota",
                f"the quotas of open segments must sum to 1, got {total} ({shares})",
            )
        )
