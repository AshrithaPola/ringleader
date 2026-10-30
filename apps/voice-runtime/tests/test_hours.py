from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from voice_runtime.config import load_deployment
from voice_runtime.config.models import BusinessHours
from voice_runtime.hours import describe_hours, describe_now, is_open, next_opening, spoken_time

CLINIC = Path(__file__).parents[3] / "deployments" / "clinic-demo" / "deployment.yaml"
NY = ZoneInfo("America/New_York")


@pytest.fixture
def hours() -> BusinessHours:
    return load_deployment(CLINIC).business_hours


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        (datetime(2026, 11, 4, 18, 30, tzinfo=NY), True),  # Wed late hours
        (datetime(2026, 11, 2, 7, 59, tzinfo=NY), False),  # Mon before open
        (datetime(2026, 11, 2, 8, 0, tzinfo=NY), True),  # opening minute is open
        (datetime(2026, 11, 2, 17, 0, tzinfo=NY), False),  # closing minute is closed
        (datetime(2026, 11, 1, 10, 0, tzinfo=NY), False),  # Sunday
        (datetime(2026, 11, 26, 10, 0, tzinfo=NY), False),  # Thanksgiving holiday
        (datetime(2026, 11, 4, 14, 0, tzinfo=UTC), True),  # 9 AM in New York
    ],
)
def test_is_open(hours: BusinessHours, when: datetime, expected: bool) -> None:
    assert is_open(hours, when) is expected


def test_next_opening_skips_sunday_and_holiday(hours: BusinessHours) -> None:
    # Wed Nov 25 after close -> Thu 26 is a holiday -> Fri 27 at 8 AM
    nxt = next_opening(hours, datetime(2026, 11, 25, 20, 0, tzinfo=NY))
    assert nxt == datetime(2026, 11, 27, 8, 0, tzinfo=NY)
    sat_noon = next_opening(hours, datetime(2026, 10, 31, 12, 30, tzinfo=NY))
    assert sat_noon == datetime(2026, 11, 2, 8, 0, tzinfo=NY)


def test_spoken_time() -> None:
    assert [spoken_time(t) for t in ("00:05", "08:00", "12:00", "19:30")] == [
        "12:05 AM",
        "8:00 AM",
        "12:00 PM",
        "7:30 PM",
    ]


def test_describe_hours_lists_every_day_and_upcoming_holidays(hours: BusinessHours) -> None:
    text = describe_hours(hours, today=date(2026, 12, 1))
    assert "Wednesday: 8:00 AM to 7:00 PM" in text
    assert "Sunday: closed" in text
    assert "November 26th" not in text  # past holidays are dropped
    assert "Friday, December 25th, 2026" in text


def test_describe_now(hours: BusinessHours) -> None:
    open_now = describe_now(hours, datetime(2026, 11, 4, 9, 15, tzinfo=NY))
    assert "Wednesday, November 4th, 2026, 9:15 AM" in open_now
    assert "open right now" in open_now
    closed = describe_now(hours, datetime(2026, 10, 30, 19, 45, tzinfo=NY))
    assert "closed right now" in closed
    assert "next opens Saturday, October 31st, 2026 at 9:00 AM" in closed
