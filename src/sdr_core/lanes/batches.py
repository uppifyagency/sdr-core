"""One category per invocation. Only the trusted host owns the cursor."""

import json
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from pathlib import Path

from sdr_core.core.codec import decode, encode

from .capacity import Band
from .prompt import LANES
from .queue import Lane, QueueSummary, ReplyState
from .quota import ObservedQuota


def size(quota: ObservedQuota) -> int:
    if quota.band not in (Band.NORMAL, Band.REDUCED):
        return 0
    left = min(quota.short_remaining, quota.long_remaining)
    return 4 if left >= 70 else 2 if quota.band == Band.NORMAL else 1


def timeout(quota: ObservedQuota) -> timedelta:
    return timedelta(minutes=5) if quota.band == Band.REDUCED else LANES[Lane.RESEARCH][0]


class Category(StrEnum):
    REVIEW = "toReview"
    SOURCE = "candidates"
    RESEARCH = "toResearch"
    CLASSIFY = "toClassify"


@dataclass(frozen=True)
class Cursor:
    last: Category | None = None
    rows: dict[str, str] = field(default_factory=dict)
    request: str | None = None


@dataclass(frozen=True)
class Assignment:
    category: Category
    ids: tuple[str, ...]
    request: str | None = None


def priority(queue: QueueSummary) -> bool:
    return bool(queue.reminders) or any(row.state == ReplyState.AGENT for row in queue.replies)


def _rotate(rows, last):
    if last not in rows:
        return rows
    start = rows.index(last) + 1
    return rows[start:] + rows[:start]


def assign(
    directory: Path, queue: QueueSummary, limit: int, sources: dict[str, tuple[str, ...]]
) -> Assignment | None:
    if priority(queue) or not 1 <= limit <= 4:
        return None
    path = directory / "research-cursor.json"
    try:
        cursor = decode(Cursor, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        cursor = Cursor()
    groups = {
        Category.REVIEW: queue.to_review,
        Category.RESEARCH: queue.to_research,
        Category.CLASSIFY: queue.to_classify,
    }
    for category in _rotate(tuple(Category), cursor.last):
        request = None
        if category == Category.SOURCE:
            if not sources:
                continue
            request = _rotate(tuple(sources), cursor.request)[0]
            rows = sources[request]
        else:
            rows = groups[category]
            if not rows:
                continue
        key = request or category.value
        ids = _rotate(rows, cursor.rows.get(key))[:limit]
        positions = {k: v for k, v in cursor.rows.items() if k in groups or k in sources}
        if ids:
            positions[key] = ids[-1]
        updated = Cursor(category, positions, request or cursor.request)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(encode(updated)), encoding="utf-8")
        temporary.replace(path)
        return Assignment(category, ids, request)
    return None
