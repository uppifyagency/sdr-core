from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from sdr_core.profile.calendar import BusinessCalendar, SendWindow
from sdr_core.profile.calendar import utc as to_utc
from sdr_core.profile.holidays import easter_sunday


def calendar(*national: str, closures: tuple[tuple[int, int], ...] = ()) -> BusinessCalendar:
    return BusinessCalendar(
        tz=ZoneInfo("Europe/Rome"),
        workdays=frozenset(range(5)),
        national=national,
        closures_yearly=frozenset(closures),
        closures_once=frozenset(),
        window=SendWindow(time(9), time(19)),
    )


ITALY = calendar("IT", closures=((12, 24), (12, 31)))
US = calendar("US")


@pytest.mark.parametrize(
    "easter",
    [date(2024, 3, 31), date(2025, 4, 20), date(2026, 4, 5), date(2027, 3, 28), date(2028, 4, 16)],
)
def test_easter_sunday_matches_known_years(easter):
    assert easter_sunday(easter.year) == easter


def test_easter_monday_is_skipped():
    assert not ITALY.is_workday(date(2027, 3, 29))
    assert ITALY.add_workdays(date(2027, 3, 26), 1) == date(2027, 3, 30)


def test_liberation_day_on_a_tuesday_is_skipped():
    assert ITALY.add_workdays(date(2028, 4, 24), 1) == date(2028, 4, 26)


def test_liberation_day_on_a_sunday_is_not_moved_to_monday():
    assert date(2027, 4, 25).weekday() == 6
    assert ITALY.add_workdays(date(2027, 4, 23), 1) == date(2027, 4, 26)


def test_weekends_are_skipped_and_start_day_need_not_be_a_workday():
    assert ITALY.add_workdays(date(2027, 5, 7), 1) == date(2027, 5, 10)
    assert ITALY.add_workdays(date(2027, 5, 8), 1) == date(2027, 5, 10)
    assert ITALY.add_workdays(date(2027, 5, 7), 6) == date(2027, 5, 17)
    assert ITALY.add_workdays(date(2027, 5, 8), 0) == date(2027, 5, 8)


def test_yearly_closures_are_skipped():
    assert ITALY.add_workdays(date(2027, 12, 23), 1) == date(2027, 12, 27)
    assert ITALY.add_workdays(date(2027, 12, 30), 1) == date(2028, 1, 3)
    assert calendar("IT").is_workday(date(2027, 12, 24))


def test_one_off_closures_apply_to_their_year_only():
    closed = BusinessCalendar(
        tz=ZoneInfo("Europe/Rome"),
        workdays=frozenset(range(5)),
        national=(),
        closures_yearly=frozenset(),
        closures_once=frozenset({date(2027, 8, 16)}),
        window=SendWindow(time(9), time(19)),
    )
    assert not closed.is_workday(date(2027, 8, 16))
    assert closed.is_workday(date(2028, 8, 16))


def test_us_federal_holidays():
    assert not US.is_workday(date(2027, 11, 25))  # Thanksgiving, 4th Thursday
    assert US.is_workday(date(2027, 11, 18))
    assert not US.is_workday(date(2027, 5, 31))  # Memorial Day, last Monday
    assert US.is_workday(date(2027, 5, 24))
    assert not US.is_workday(date(2027, 7, 5))  # 4 July is a Sunday, observed Monday
    assert not US.is_workday(date(2027, 1, 18))  # MLK Day, 3rd Monday
    assert US.is_workday(date(2027, 3, 29))  # no Easter Monday in the US set


def test_us_new_year_on_saturday_is_observed_the_friday_before():
    assert not US.is_workday(date(2027, 12, 31))
    assert date(2027, 12, 31) in US.holidays(2027)
    assert date(2027, 12, 31) not in US.holidays(2028)


def test_send_window_is_none_on_non_workdays():
    assert ITALY.send_window(date(2027, 3, 30)) == (time(9), time(19))
    assert ITALY.send_window(date(2027, 3, 29)) is None
    assert ITALY.send_window(date(2027, 3, 27)) is None


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


def test_send_window_uses_the_profile_timezone():
    assert ITALY.in_send_window(utc(2027, 1, 12, 8, 30))  # 09:30 in Rome
    assert not ITALY.in_send_window(utc(2027, 1, 12, 7, 30))  # 08:30 in Rome
    assert not ITALY.in_send_window(utc(2027, 1, 12, 18, 30))  # 19:30 in Rome
    assert ITALY.in_send_window(utc(2027, 1, 12, 17, 59))  # 18:59 in Rome
    assert not ITALY.in_send_window(utc(2027, 1, 12, 18, 0))  # 19:00, end is exclusive
    assert not ITALY.in_send_window(utc(2027, 3, 29, 10, 0))  # Easter Monday


def test_send_window_follows_daylight_saving_time():
    # Rome moves to UTC+2 on Sunday 2026-03-29: 07:30 UTC is 08:30 before, 09:30 after.
    assert not ITALY.in_send_window(utc(2026, 3, 27, 7, 30))
    assert ITALY.in_send_window(utc(2026, 3, 30, 7, 30))
    assert ITALY.in_send_window(utc(2026, 3, 27, 17, 30))
    assert not ITALY.in_send_window(utc(2026, 3, 30, 17, 30))


def test_local_date_crosses_midnight_in_the_profile_timezone():
    assert ITALY.local_date(utc(2027, 1, 11, 23, 30)) == date(2027, 1, 12)


def test_naive_instants_are_rejected():
    with pytest.raises(ValueError, match="timezone-aware"):
        ITALY.in_send_window(datetime(2027, 1, 12, 10, 0))


def test_san_francesco_is_an_italian_holiday_from_2026_only():
    assert not ITALY.is_workday(date(2027, 10, 4))  # Monday, Legge 151/2025
    assert ITALY.is_workday(date(2021, 10, 4))  # Monday, before the law


def test_juneteenth_exists_from_2021_only():
    assert not US.is_workday(date(2021, 6, 18))  # Saturday 19th observed on Friday
    assert US.is_workday(date(2020, 6, 19))  # Friday, before the law


def test_negative_count_is_rejected():
    with pytest.raises(ValueError):
        ITALY.add_workdays(date(2027, 3, 30), -1)


def at(text: str) -> datetime:
    return datetime.fromisoformat(text)


def test_working_minutes_skip_weekend_holiday_and_closed_hours():
    # Friday 18:50 local to Tuesday 09:20, with the Monday closed: 10 + 20 minutes.
    closed = calendar("IT", closures=((3, 30),))
    start, end = at("2026-03-27T17:50:00+00:00"), at("2026-03-31T09:20:00+02:00")
    assert closed.working_minutes(start, end) == 30
    assert ITALY.working_minutes(start, end) == 30 + 600
    assert closed.working_minutes(start, at("2026-03-31T09:20:01+02:00")) == 1801 / 60


def test_working_minutes_use_the_local_day_and_window_of_the_calendar():
    # 23:15 UTC is already the next local day, before opening.
    assert (
        ITALY.working_minutes(at("2026-12-09T23:15:00+00:00"), at("2026-12-10T09:10+01:00")) == 10
    )
    early = BusinessCalendar(
        tz=ZoneInfo("Europe/Rome"),
        workdays=frozenset({6}),
        national=(),
        closures_yearly=frozenset(),
        closures_once=frozenset(),
        window=SendWindow(time(1), time(4)),
    )
    # Sunday 29 March 2026 loses the hour from 02:00 to 03:00.
    assert early.working_minutes(at("2026-03-29T00:00+01:00"), at("2026-03-29T12:00+02:00")) == 120
    assert ITALY.working_minutes(at("2026-12-10T09:00+01:00"), at("2026-12-10T09:00+01:00")) == 0


def test_working_minutes_reject_reversed_or_naive_instants():
    with pytest.raises(ValueError):
        ITALY.working_minutes(at("2026-12-10T10:00+01:00"), at("2026-12-10T09:00+01:00"))
    with pytest.raises(ValueError):
        ITALY.working_minutes(datetime(2026, 12, 10, 9), at("2026-12-10T10:00+01:00"))


def test_working_minutes_order_instants_not_wall_clocks_in_the_repeated_hour():
    # 02:50 summer time comes before 02:10 standard time on 25 October 2026.
    start, end = at("2026-10-25T00:50:00+00:00"), at("2026-10-25T01:10:00+00:00")
    assert ITALY.working_minutes(start, end) == 0
    rome = ZoneInfo("Europe/Rome")
    assert ITALY.working_minutes(start.astimezone(rome), end.astimezone(rome)) == 0
    night = BusinessCalendar(
        tz=rome,
        workdays=frozenset({6}),
        national=(),
        closures_yearly=frozenset(),
        closures_once=frozenset(),
        window=SendWindow(time(0), time(4)),
    )
    assert night.working_minutes(start.astimezone(rome), end.astimezone(rome)) == 20
    assert night.working_minutes(at("2026-10-24T22:00+00:00"), at("2026-10-25T12:00+00:00")) == 300
    with pytest.raises(ValueError):
        ITALY.working_minutes(end.astimezone(rome), start.astimezone(rome))


@pytest.mark.parametrize(
    "zone", ["Europe/Rome", "America/Los_Angeles", "Pacific/Kiritimati", "UTC"]
)
@pytest.mark.parametrize("offset", [-12, 0, 14])
@pytest.mark.parametrize("edge", [datetime.min, datetime.max])
def test_instants_near_the_calendar_limits_have_a_day(zone, offset, edge):
    plan = replace(calendar("IT", "US", closures=((12, 24),)), tz=ZoneInfo(zone))
    instant = edge.replace(tzinfo=timezone(timedelta(hours=offset)))
    assert abs((plan.local_date(instant) - edge.date()).days) <= 1
    assert to_utc(instant).utcoffset() == timedelta(0)
    plan.in_send_window(instant)
    assert plan.add_workdays(plan.local_date(instant), 5) >= plan.local_date(instant)
    assert plan.working_minutes(instant, instant) == 0


def test_workdays_stop_at_the_last_date():
    assert ITALY.add_workdays(date(9999, 12, 30), 5) == date.max
    assert US.is_workday(date.max) and US.is_workday(date(1, 1, 2))
