"""Local spending policy. The provider alone determines when a pause ends."""

import json
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from sdr_core.core.codec import decode

from .queue import Lane, QueueSummary, _unique_keys
from .usage import RunStatus, instant, read_usage


class Band(StrEnum):
    OFF = "off"
    NORMAL = "normal"
    REDUCED = "reduced"
    PRIORITY = "priority"
    REPLIES = "replies"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Weights:
    input: int
    cached: int
    output: int


@dataclass(frozen=True)
class Thresholds:
    normal: int = 50
    reduced: int = 30
    priority: int = 15


@dataclass(frozen=True)
class Window:
    observed_reset: datetime
    until: datetime
    budget: int
    weights: Weights
    thresholds: Thresholds = Thresholds()

    def __post_init__(self):
        w = self.weights
        t = self.thresholds
        if (
            self.budget <= 0
            or min(w.input, w.cached, w.output) < 0
            or not any((w.input, w.cached, w.output))
        ):
            raise ValueError("invalid budget or weights")
        if not 100 >= t.normal > t.reduced > t.priority > 0:
            raise ValueError("invalid thresholds")


def _spent(directory: Path, window: Window, now: datetime) -> int | None:
    # Read across the boundary to catch unfinished runs and runs spanning a reset.
    usage = read_usage(directory)
    if usage["anomalies"] or not usage["runs"]:
        return None
    w = window.weights
    spent = 0
    for run in usage["runs"]:
        start = instant(run["startedAt"])
        end = instant(run["finishedAt"])
        if not end or end > now or run["status"] in (None, RunStatus.RUNNING):
            return None
        if start < window.observed_reset:
            if end > window.observed_reset:
                return None
            continue
        if None in (run["netInput"], run["cached"], run["output"]):
            return None
        spent += run["netInput"] * w.input + run["cached"] * w.cached + run["output"] * w.output
    return spent


def estimate(directory: Path, now: datetime, resume_at: datetime | None = None) -> Band:
    try:
        try:
            text = (directory / "capacity.json").read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return Band.OFF
        window = decode(Window, json.loads(text, object_pairs_hook=_unique_keys))
        if not window.observed_reset <= now < window.until:
            return Band.UNKNOWN
        if resume_at and window.observed_reset < resume_at:
            return Band.UNKNOWN
        spent = _spent(directory, window, now)
    except (OSError, ValueError, TypeError, RecursionError, OverflowError):
        return Band.UNKNOWN
    if spent is None:
        return Band.UNKNOWN
    percent = (window.budget - spent) * 100 // window.budget
    thresholds = window.thresholds
    if percent >= thresholds.normal:
        return Band.NORMAL
    if percent >= thresholds.reduced:
        return Band.REDUCED
    if percent >= thresholds.priority:
        return Band.PRIORITY
    return Band.REPLIES


def excluded(band: Band, queue: QueueSummary, now: datetime) -> set[Lane]:
    """Restrict candidates before stall fallback. Never grant a send slot."""
    if band in (Band.OFF, Band.NORMAL):
        return set()
    if band == Band.REDUCED:
        return {Lane.RESEARCH} if now.minute // 10 % 2 else set()
    if band == Band.PRIORITY and queue.follow_ups and queue.sendable_now > 0:
        return {Lane.RESEARCH}
    return {Lane.RESEARCH, Lane.OUTREACH}
