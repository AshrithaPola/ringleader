"""Business hours: spoken descriptions and open/closed at a given moment.

Open/closed is computed here rather than left to the LLM, which is unreliable at date arithmetic.
"""

import re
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
        f"local time ({bh.timezone})."
    )
    if is_open(bh, now):
        return text + " We're open right now."
    text += " We're closed right now."
    nxt = next_opening(bh, now)
    if nxt:
        text += f" It next opens {spoken_date(nxt.date())} at {spoken_time(f'{nxt:%H:%M}')}."
    return text


# -- hours said by the runtime, never by the model (D79) -----------------------------------------


def _short_time(hhmm: str) -> str:
    t = time.fromisoformat(hhmm)
    if (t.hour, t.minute) == (12, 0):
        return "noon"
    minutes = f":{t.minute:02d}" if t.minute else ""
    return f"{t.hour % 12 or 12}{minutes} {'AM' if t.hour < 12 else 'PM'}"


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def spoken_hours(bh: BusinessHours, now: datetime) -> str:
    """The week's hours, whether we're open now, and a holiday in the next two weeks, from the
    deployment's `business_hours`: what Ava says when asked, in place of the model's words.
    Live, gpt-oss-20b said Friday closes at 5 (it closes at 4) and left Saturday out."""
    groups: dict[str, list[str]] = {}
    closed: list[str] = []
    for i, key in enumerate(DAYS):
        ranges: list[TimeRange] = getattr(bh.weekly, key)
        if not ranges:
            closed.append(DAY_NAMES[i])
            continue
        spans = " and ".join(
            f"from {_short_time(r.open)} to {_short_time(r.close)}" for r in ranges
        )
        groups.setdefault(spans, []).append(DAY_NAMES[i])
    parts = [f"{_join(days)} {spans}" for spans, days in groups.items()]
    text = "We're open " + (", ".join(parts[:-1]) + ", and " + parts[-1] if len(parts) > 1
                            else parts[0]) + "." if parts else "We're closed every day."  # fmt: skip
    if parts and closed:
        text += f" We're closed on {_join(closed)}."
    local = now.astimezone(ZoneInfo(bh.timezone))
    if is_open(bh, now):
        today = _ranges(bh, local.date())
        until = next(r.close for r in today if r.open <= f"{local:%H:%M}" < r.close)
        text += f" We're open now, until {_short_time(until)} today."
    else:
        nxt = next_opening(bh, now)
        if nxt is not None:
            day = nxt.date()
            when = ("later today" if day == local.date() else "tomorrow"
                    if day == local.date() + timedelta(days=1) else DAY_NAMES[day.weekday()])  # fmt: skip
            text += (
                f" We're closed right now; we open again {when} at {_short_time(f'{nxt:%H:%M}')}."
            )
    soon = [h for h in bh.holidays or [] if local.date() <= h <= local.date() + timedelta(days=14)]
    if soon:
        text += " We're also closed for the holiday on " + _join([
            spoken_date(h).rsplit(",", 1)[0] for h in soon]) + "."  # fmt: skip
    return text


_DAY = r"(?:mon|tues|wednes|thurs|fri|satur|sun)days?"
HOURS_QUESTION = re.compile(
    r"\b(?:(?:your|the|opening|office|clinic|business)\s+hours|hours\s+of\s+operation"
    r"|what\s+(?:are|r)\s+(?:your|the)\s+hours|what\s+time\s+do\s+you\s+(?:guys\s+)?(?:open|close)"
    r"|when\s+do\s+you\s+(?:guys\s+)?(?:open|close)|when\s+are\s+you\s+(?:guys\s+)?open"
    r"|(?:is|are)\s+(?:the\s+)?(?:office|clinic|you|you\s+guys)\s+(?:still\s+)?(?:open|closed)"
    r"|how\s+late\s+are\s+you\s+open"
    rf"|(?:you|you\s+guys)\s+open\s+(?:on\s+)?(?:today|tomorrow|now|this\s+\w+|weekends?|{_DAY}))\b"
)
# What an hours question is made of: when only these words are left, the turn asked nothing else.
HOURS_WORDS = frozenset(
    [
        "what",
        "when",
        "are",
        "is",
        "r",
        "your",
        "the",
        "you",
        "guys",
        "open",
        "opening",
        "opened",
        "closed",
        "close",
        "closing",
        "hours",
        "hour",
        "time",
        "times",
        "do",
        "does",
        "on",
        "at",
        "today",
        "tomorrow",
        "now",
        "right",
        "this",
        "week",
        "weekend",
        "weekends",
        "late",
        "early",
        "until",
        "till",
        "how",
        "of",
        "operation",
        "and",
        "or",
        "still",
        "again",
        "office",
        "clinic",
        "business",
        "also",
        "just",
        "so",
        "hi",
        "hello",
        "hey",
        "um",
        "uh",
        "oh",
        "i",
        "was",
        "wondering",
        "can",
        "could",
        "tell",
        "me",
        "please",
        "thanks",
        "thank",
        "you",
        "okay",
        "ok",
        "um",
        "quick",
        "question",
        "day",
        "days",
        "tonight",
        "morning",
        "afternoon",
        "evening",
    ]
)


def asks_hours(text: str) -> bool:
    return bool(HOURS_QUESTION.search(_plain(text)))


def only_hours(text: str) -> bool:
    """The turn asks about opening hours and nothing else ("Hi, what are your hours on
    Saturday?"), so the hours answer is the whole reply."""
    said = re.findall(r"[a-z']+", _plain(text))
    days = {d.lower() for d in DAY_NAMES} | {d.lower() + "s" for d in DAY_NAMES}
    return asks_hours(text) and all(w in HOURS_WORDS or w in days for w in said)


def _plain(text: str) -> str:
    return text.lower().replace("\u2019", "'")
