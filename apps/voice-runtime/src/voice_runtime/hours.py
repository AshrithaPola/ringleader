"""Business hours: spoken descriptions and open/closed at a given moment.

Open/closed is computed here rather than left to the LLM, which is unreliable at date arithmetic.
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from voice_runtime.config.models import BusinessHours, TimeRange

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")  # index matches date.weekday()
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def spoken_time(hhmm: str) -> str:
    t = time.fromisoformat(hhmm)
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def spoken_date(d: date) -> str:
    suffix = "th" if 11 <= d.day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(d.day % 10, "th")
    return f"{DAY_NAMES[d.weekday()]}, {d:%B} {d.day}{suffix}, {d.year}"


def _ranges(bh: BusinessHours, day: date) -> list[TimeRange]:
    if day in (bh.holidays or []):
        return []
    ranges: list[TimeRange] = getattr(bh.weekly, DAYS[day.weekday()])
    return ranges


def is_open(bh: BusinessHours, now: datetime) -> bool:
    local = now.astimezone(ZoneInfo(bh.timezone))
    hhmm = f"{local:%H:%M}"
    return any(r.open <= hhmm < r.close for r in _ranges(bh, local.date()))


def next_opening(bh: BusinessHours, now: datetime) -> datetime | None:
    tz = ZoneInfo(bh.timezone)
    local = now.astimezone(tz)
    for offset in range(15):  # two weeks covers any holiday run
        day = local.date() + timedelta(days=offset)
        for r in _ranges(bh, day):
            start = datetime.combine(day, time.fromisoformat(r.open), tz)
            if start > local:
                return start
    return None


def describe_hours(bh: BusinessHours, today: date) -> str:
    lines = []
    for i, key in enumerate(DAYS):
        ranges: list[TimeRange] = getattr(bh.weekly, key)
        spans = " and ".join(f"{spoken_time(r.open)} to {spoken_time(r.close)}" for r in ranges)
        lines.append(f"{DAY_NAMES[i]}: {spans or 'closed'}")
    upcoming = sorted(h for h in bh.holidays or [] if h >= today)
    if upcoming:
        lines.append("Closed for holidays on: " + "; ".join(spoken_date(h) for h in upcoming))
    return "\n".join(lines)


def describe_now(bh: BusinessHours, now: datetime) -> str:
    local = now.astimezone(ZoneInfo(bh.timezone))
    text = (
        f"Right now it is {spoken_date(local.date())}, {spoken_time(f'{local:%H:%M}')} "
        f"clinic time ({bh.timezone})."
    )
    if is_open(bh, now):
        return text + " The clinic is open right now."
    text += " The clinic is closed right now."
    nxt = next_opening(bh, now)
    if nxt:
        text += f" It next opens {spoken_date(nxt.date())} at {spoken_time(f'{nxt:%H:%M}')}."
    return text
