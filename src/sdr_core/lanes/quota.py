"""Admission from a trusted host snapshot. No provider or model access."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sdr_core.core.codec import decode

from .capacity import Band, estimate
from .queue import _unique_keys


@dataclass(frozen=True)
class ObservedQuota:
    observed_at: datetime
    short_remaining: int
    long_remaining: int
    limit_reached: bool
    short_reset: datetime
    long_reset: datetime

    @property
    def band(self) -> Band:
        if self.limit_reached or self.short_remaining < 40 or self.long_remaining < 33:
            return Band.REPLIES
        return Band.NORMAL if min(self.short_remaining, self.long_remaining) >= 50 else Band.REDUCED

    @property
    def continue_research(self) -> bool:
        """For a fresh sample at a cooperative checkpoint, never for admission."""
        return not self.limit_reached and self.short_remaining > 35 and self.long_remaining > 31


@dataclass(frozen=True)
class _Config:
    enabled: bool


@dataclass(frozen=True)
class _Window:
    minutes: int
    used_percent: int
    resets_at: datetime


@dataclass(frozen=True)
class _Sample:
    observed_at: datetime
    limit_reached: bool
    windows: tuple[_Window, ...]

    def validate(self, now: datetime, resume_at: datetime | None) -> ObservedQuota:
        if not timedelta() <= now - self.observed_at <= timedelta(seconds=60):
            raise ValueError("outside freshness interval")
        if resume_at and self.observed_at < resume_at:
            raise ValueError("sample predates provider reset")
        if sorted(w.minutes for w in self.windows) != [300, 10080]:
            raise ValueError("expected both quota windows")
        remaining = {}
        for window in self.windows:
            if not 0 <= window.used_percent <= 100:
                raise ValueError("invalid usage")
            if not now < window.resets_at <= self.observed_at + timedelta(minutes=window.minutes):
                raise ValueError("invalid reset")
            remaining[window.minutes] = 100 - window.used_percent
        resets = {w.minutes: w.resets_at for w in self.windows}
        return ObservedQuota(
            self.observed_at,
            remaining[300],
            remaining[10080],
            self.limit_reached,
            resets[300],
            resets[10080],
        )


def _read(path: Path) -> object:
    if not path.is_file():
        raise ValueError("expected a regular file")
    with path.open("rb") as stream:
        raw = stream.read(8193)
    if len(raw) > 8192:
        raise ValueError("oversized quota input")
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_keys)


def capacity(
    directory: Path, now: datetime, resume_at: datetime | None = None
) -> tuple[Band, ObservedQuota | None]:
    """Only absence or explicit opt-out permits the local estimate."""
    config = directory / "quota.json"
    try:
        try:
            config.lstat()
        except FileNotFoundError:
            return estimate(directory, now, resume_at), None
        if not decode(_Config, _read(config)).enabled:
            return estimate(directory, now, resume_at), None
        sample = decode(_Sample, _read(directory / "quota-sample.json"))
        quota = sample.validate(now, resume_at)
    except (OSError, ValueError, TypeError, RecursionError, OverflowError):
        return Band.UNKNOWN, None
    return quota.band, quota
