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


# -- hours said by the runtime (D79) -----------------------------------------------------------


def test_spoken_hours_say_the_week_from_config_and_whether_we_are_open(
    hours: BusinessHours,
) -> None:
    from voice_runtime.hours import spoken_hours

    monday_10 = spoken_hours(hours, datetime(2030, 3, 4, 10, 0, tzinfo=NY))
    assert monday_10.startswith(
        "We're open Monday, Tuesday and Thursday from 8 AM to 5 PM, Wednesday from 8 AM to 7 PM, "
        "Friday from 8 AM to 4 PM, and Saturday from 9 AM to noon. We're closed on Sunday."
    )
    assert monday_10.endswith("We're open now, until 5 PM today.")
    evening = spoken_hours(hours, datetime(2030, 3, 4, 21, 0, tzinfo=NY))
    assert evening.endswith("We're closed right now; we open again tomorrow at 8 AM.")


def test_spoken_hours_name_a_holiday_in_the_next_two_weeks(hours: BusinessHours) -> None:
    from voice_runtime.hours import spoken_hours

    said = spoken_hours(hours, datetime(2026, 12, 19, 13, 0, tzinfo=NY))  # Saturday afternoon
    assert "we open again Monday at 8 AM" in said
    assert said.endswith("closed for the holiday on Friday, December 25th and Friday, January 1st.")


@pytest.mark.parametrize(
    ("text", "asks", "only"),
    [
        ("What are your hours?", True, True),
        ("Hi, what time do you close today?", True, True),
        ("Are you open on Saturday?", True, True),
        ("Is the office open tomorrow?", True, True),
        ("When are you guys open?", True, True),
        ("What are your hours? I'd also like to book a checkup.", True, False),
        ("How much notice do you need, like 24 hours?", False, False),
        ("Do you have anything open on Tuesday?", False, False),
        ("Can I come in Saturday morning?", False, False),
    ],
)
def test_hours_questions(text: str, asks: bool, only: bool) -> None:
    from voice_runtime.hours import asks_hours, only_hours

    assert (asks_hours(text), only_hours(text)) == (asks, only)
