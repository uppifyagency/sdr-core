"""The business calendar: which days are workdays and when mail may go out. Pure, no I/O."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import cache
from zoneinfo import ZoneInfo

from sdr_core.profile.holidays import NATIONAL_SETS


@dataclass(frozen=True)
class SendWindow:
    start: time
    end: time


@cache
def _holidays(
    national: tuple[str, ...],
    closures_yearly: frozenset[tuple[int, int]],
    closures_once: frozenset[date],
    year: int,
) -> frozenset[date]:
    # An observed holiday can move across New Year (US: Saturday 1 Jan is observed on
    # Friday 31 Dec), so next year's rules are resolved too and filtered by year.
    rules = [rule for name in national for rule in NATIONAL_SETS[name]]
    national_days = {rule.on(y) for rule in rules for y in (year, year + 1)}
    return frozenset(
        {day for day in national_days if day is not None and day.year == year}
        | {date(year, month, day) for month, day in closures_yearly}
        | {day for day in closures_once if day.year == year}
    )


@dataclass(frozen=True)
class BusinessCalendar:
    tz: ZoneInfo
    workdays: frozenset[int]  # 0 = Monday
    national: tuple[str, ...]  # keys of NATIONAL_SETS
    closures_yearly: frozenset[tuple[int, int]]  # (month, day)
    closures_once: frozenset[date]
    window: SendWindow

    def holidays(self, year: int) -> frozenset[date]:
        return _holidays(self.national, self.closures_yearly, self.closures_once, year)

    def is_workday(self, day: date) -> bool:
        return day.weekday() in self.workdays and day not in self.holidays(day.year)

    def add_workdays(self, day: date, count: int) -> date:
        """Step forward one day at a time, counting workdays only; `day` itself need not be one."""
        if count < 0:
            raise ValueError("count must be >= 0")
        while count > 0:
            day += timedelta(days=1)
            if self.is_workday(day):
                count -= 1
        return day

    def send_window(self, day: date) -> tuple[time, time] | None:
        return (self.window.start, self.window.end) if self.is_workday(day) else None

    def local_date(self, instant: datetime) -> date:
        return self._local(instant).date()

    def in_send_window(self, instant: datetime) -> bool:
        local = self._local(instant)
        window = self.send_window(local.date())
        return window is not None and window[0] <= local.time() < window[1]

    def working_minutes(self, start: datetime, end: datetime) -> float:
        """Minutes of [start, end) inside the window on workdays. Holidays count for nothing.

        A window edge inside a skipped or repeated local hour is taken at its first reading.
        """
        first, last = self._local(start), self._local(end)
        # Compare instants in UTC: two local times in one zone compare as wall clock time.
        begin, finish = start.astimezone(UTC), end.astimezone(UTC)
        if finish < begin:
            raise ValueError("end precedes start")
        total = timedelta()
        for offset in range((last.date() - first.date()).days + 1):
            day = first.date() + timedelta(days=offset)
            if self.is_workday(day):
                opening = datetime.combine(day, self.window.start, self.tz).astimezone(UTC)
                closing = datetime.combine(day, self.window.end, self.tz).astimezone(UTC)
                total += max(min(finish, closing) - max(begin, opening), timedelta())
        return total.total_seconds() / 60

    def _local(self, instant: datetime) -> datetime:
        if instant.tzinfo is None:
            raise ValueError("instant must be timezone-aware")
        return instant.astimezone(self.tz)
