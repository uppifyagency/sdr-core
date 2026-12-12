"""National holiday rule sets. Pure data and pure functions."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from types import MappingProxyType

MON, TUE, WED, THU, FRI, SAT, SUN = range(7)


@dataclass(frozen=True)
class Fixed:
    """The same month and day every year, from the year the law created it."""

    month: int
    day: int
    # US federal rule: a Saturday holiday is observed on Friday, a Sunday one on Monday.
    observed: bool = False
    since: int = 1

    def on(self, year: int) -> date | None:
        if year < self.since:
            return None
        day = date(year, self.month, self.day)
        if self.observed and day.weekday() == SAT:
            return day - timedelta(days=1)
        if self.observed and day.weekday() == SUN:
            return day + timedelta(days=1)
        return day


@dataclass(frozen=True)
class EasterOffset:
    """Easter Sunday plus a number of days (1 = Easter Monday)."""

    days: int

    def on(self, year: int) -> date:
        return easter_sunday(year) + timedelta(days=self.days)


@dataclass(frozen=True)
class NthWeekday:
    """The n-th given weekday (0 = Monday) of a month; n = -1 means the last one."""

    month: int
    weekday: int
    n: int

    def on(self, year: int) -> date:
        if self.n > 0:
            first = date(year, self.month, 1)
            return first + timedelta(days=(self.weekday - first.weekday()) % 7 + 7 * (self.n - 1))
        next_month = date(year + self.month // 12, self.month % 12 + 1, 1)
        last = next_month - timedelta(days=1)
        return last - timedelta(days=(last.weekday() - self.weekday) % 7 + 7 * (-self.n - 1))


Rule = Fixed | EasterOffset | NthWeekday


def easter_sunday(year: int) -> date:
    """Gregorian Easter Sunday (anonymous computus, Meeus/Jones/Butcher)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1)


NATIONAL_SETS: Mapping[str, tuple[Rule, ...]] = MappingProxyType(
    {
        "IT": (
            Fixed(1, 1),
            Fixed(1, 6),
            Fixed(4, 25),
            Fixed(5, 1),
            Fixed(6, 2),
            Fixed(8, 15),
            Fixed(10, 4, since=2026),  # San Francesco, Legge 151/2025
            Fixed(11, 1),
            Fixed(12, 8),
            Fixed(12, 25),
            Fixed(12, 26),
            EasterOffset(1),
        ),
        "US": (
            Fixed(1, 1, observed=True),
            NthWeekday(1, MON, 3),
            NthWeekday(2, MON, 3),
            NthWeekday(5, MON, -1),
            Fixed(6, 19, observed=True, since=2021),  # Juneteenth
            Fixed(7, 4, observed=True),
            NthWeekday(9, MON, 1),
            NthWeekday(10, MON, 2),
            Fixed(11, 11, observed=True),
            NthWeekday(11, THU, 4),
            Fixed(12, 25, observed=True),
        ),
    }
)
