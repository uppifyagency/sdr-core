from datetime import timedelta

import pytest

from sdr_core.adapters.scheduler.base import SchedulerError, parse_every, parse_name


@pytest.mark.parametrize(
    ("text", "expected"),
    [("30m", 30), ("2h", 120), ("1d", 1440), ("90s", None), ("60s", 1), ("120s", 2)],
)
def test_parse_every(text, expected):
    if expected is None:
        with pytest.raises(SchedulerError, match="whole number of minutes"):
            parse_every(text)
    else:
        assert parse_every(text) == timedelta(minutes=expected)


@pytest.mark.parametrize("text", ["", "30", "m", "1.5h", "-5m", "30 min", "0m", "30s"])
def test_parse_every_rejects(text):
    with pytest.raises(SchedulerError):
        parse_every(text)


@pytest.mark.parametrize("name", ["default", "a", "nightly-sync-2"])
def test_parse_name_accepts(name):
    assert parse_name(name) == name


@pytest.mark.parametrize("name", ["", "-x", "Upper", "a b", "a/b", "a.b", "x" * 42])
def test_parse_name_rejects(name):
    with pytest.raises(SchedulerError):
        parse_name(name)
