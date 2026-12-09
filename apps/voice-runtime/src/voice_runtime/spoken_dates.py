"""Days and times in spoken text, for the booking path (D63).

- named_day: the day a caller asks for ("Tuesday", "tomorrow", "March 5th"), so the runtime can
  search for open times itself instead of the model asking "morning or afternoon?" first.
- stated_days / stated_times: the dates and clock times a reply from the model states, so the
  output guardrail can hold them to what this call actually offered.

Text matching, not a model: days are weekday names, today/tomorrow and month + day; a month and
day followed by a year ("January second, 1980") is a date of birth, not a day to book.
"""

import re
from datetime import date, timedelta

from voice_runtime.hours import DAY_NAMES
from voice_runtime.readback import CLAUSE_END, HOUR_WORDS, MINUTE_WORDS, NOT_THIS, SPOKEN_TIME

MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august",
          "september", "october", "november", "december")  # fmt: skip
_ORDINAL_WORDS = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth",
                  "ninth", "tenth", "eleventh", "twelfth", "thirteenth", "fourteenth",
                  "fifteenth", "sixteenth", "seventeenth", "eighteenth", "nineteenth",
                  "twentieth")  # fmt: skip
ORDINALS = {w: i for i, w in enumerate(_ORDINAL_WORDS, start=1)}
for _i, _w in enumerate(_ORDINAL_WORDS[:9], start=1):
    ORDINALS[f"twenty {_w}"] = ORDINALS[f"twenty-{_w}"] = 20 + _i
ORDINALS |= {"thirtieth": 30, "thirty first": 31, "thirty-first": 31}
_DAY_NUM = (
    r"(?P<num>\d{1,2})(?:st|nd|rd|th)?\b|(?P<ord>"
    + "|".join(sorted((re.escape(w) for w in ORDINALS), key=len, reverse=True))
    + r")\b"
)
_MONTH = r"(?P<month>" + "|".join(MONTHS) + r"|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\.?"
MONTH_DAY = re.compile(rf"\b{_MONTH}\s+(?:the\s+)?(?:{_DAY_NUM})", re.I)
DAY_OF_MONTH = re.compile(rf"\bthe\s+(?:{_DAY_NUM})\s+of\s+{_MONTH}", re.I)
# A year straight after a date: it's a date of birth or another past date, not a day to book.
YEAR_AFTER = re.compile(r"^,?\s*(?:\d{4}\b|nineteen|twenty|two thousand)", re.I)
WEEKDAY = re.compile(r"\b(" + "|".join(DAY_NAMES) + r")s?\b", re.I)
RELATIVE = re.compile(r"\b(today|tomorrow)\b", re.I)
PART_OF_DAY = re.compile(r"\b(morning|afternoon|evening)s?\b", re.I)
BIRTH = re.compile(r"\b(?:born|birth|dob|birthday)\b", re.I)


def _month(word: str) -> int:
    word = word.lower().rstrip(".")
    return next(i for i, m in enumerate(MONTHS, start=1) if m.startswith(word[:3]))


def _day_number(m: re.Match[str]) -> int:
    if m.group("num"):
        return int(m.group("num"))
    return ORDINALS[re.sub(r"\s+", " ", m.group("ord").lower())]


def _negated(text: str, start: int) -> bool:
    return bool(NOT_THIS.search(CLAUSE_END.split(text[:start])[-1]))


def _calendar_days(text: str) -> list[tuple[int, int, int, bool]]:
    """(position, month, day, has_year) for each month-and-day in the text."""
    out = []
    for pattern in (MONTH_DAY, DAY_OF_MONTH):
        for m in pattern.finditer(text):
            day = _day_number(m)
            if 1 <= day <= 31:
                has_year = bool(YEAR_AFTER.match(text[m.end() :]))
                out.append((m.start(), _month(m.group("month")), day, has_year))
    return out


def _upcoming(month: int, day: int, today: date) -> date | None:
    for year in (today.year, today.year + 1):
        try:
            when = date(year, month, day)
        except ValueError:
            return None
        if when >= today:
            return when
    return None


def named_day(text: str, today: date) -> tuple[date, str | None] | None:
    """The day the caller asks for, and the part of it if they name one, or None.

    The last day named and not taken back wins ("not Tuesday, Wednesday" is Wednesday). A
    weekday is the next one from today (today's own weekday is today). A month and day
    followed by a year, or said with "born" in the same clause, is not a day to book."""
    found: list[tuple[int, date]] = []
    for m in WEEKDAY.finditer(text):
        if _negated(text, m.start()):
            continue
        wanted = [n.lower() for n in DAY_NAMES].index(m.group(1).lower())
        found.append((m.start(), today + timedelta(days=(wanted - today.weekday()) % 7)))
    for m in RELATIVE.finditer(text):
        if not _negated(text, m.start()):
            found.append((m.start(), today + timedelta(days=m.group(1).lower() == "tomorrow")))
    for start, month, day, has_year in _calendar_days(text):
        clause = CLAUSE_END.split(text[:start])[-1]
        if has_year or BIRTH.search(clause) or _negated(text, start):
            continue
        when = _upcoming(month, day, today)
        if when is not None:
            found.append((start, when))
    if not found:
        return None
    part = PART_OF_DAY.search(text)
    return max(found)[1], part.group(1).lower() if part else None


# -- what a reply from the model states ------------------------------------------------------

# Between two times in a list: "10, 11 or 2 PM", "ten or eleven", "from 2 to 4".
LIST_GAP = re.compile(r"^[\s,]*(?:or|and|to|through|-|\u2013)?[\s,]*$", re.I)
# Before a bare hour, these make it a time: "at ten", "around 3".
AT = re.compile(r"\b(?:at|around|about|by|until|till|before|after|from)\s+$", re.I)
MONTH_BEFORE = re.compile(rf"\b{_MONTH}\s+(?:the\s+)?$", re.I)


def stated_times(text: str) -> list[tuple[int, int, str | None]]:
    """Clock times a sentence states, as (hour, minute, "am"/"pm"/None), leaving out those
    said as "not that one" ("I don't have 9 AM" commits to nothing).

    A bare number is a time only when it reads as one: with a.m./p.m., o'clock or minutes, after
    "at" or "around", or in a list with such a time ("10 or 11 AM"). "Three openings" is not."""
    text = text.replace("\u2019", "'")
    matches: list[re.Match[str]] = []
    times: list[bool] = []  # does each match read as a time
    for m in SPOKEN_TIME.finditer(text):
        word = (m.group("word") or "").lower()
        if word == "one" and not (m.group("mword") or m.group("half")):
            continue  # "the afternoon one", "one moment": a pronoun or a count, not 1:00
        if MONTH_BEFORE.search(text[: m.start()]):
            continue  # "March 5": a day of the month
        qualified = bool(m.group("min") or m.group("mword") or m.group("half") or
                         word in ("noon", "midday") or AT.search(text[: m.start()]))  # fmt: skip
        matches.append(m)
        times.append(qualified)
    changed = True
    while changed:  # a bare hour listed next to a time is a time too
        changed = False
        for i, m in enumerate(matches):
            if times[i]:
                continue
            for j in (i - 1, i + 1):
                if 0 <= j < len(matches) and times[j]:
                    a, b = (matches[j], m) if j < i else (m, matches[j])
                    if LIST_GAP.match(text[a.end() : b.start()]):
                        times[i] = changed = True
                        break
    out: list[tuple[int, int, str | None]] = []
    for m, qualified in zip(matches, times, strict=True):
        if not qualified or _negated(text, m.start()):
            continue
        out.extend(_as_time(m))
    return out


def _as_time(m: re.Match[str]) -> list[tuple[int, int, str | None]]:
    word = (m.group("word") or "").lower()
    if word in ("noon", "midday"):
        return [(12, 0, "pm")]
    hour = int(m.group("num")) if m.group("num") else HOUR_WORDS[word]
    if hour > 23:
        return []
    minute = int(m.group("min")) if m.group("min") else 0
    if m.group("mword"):
        minute = MINUTE_WORDS.get(re.sub(r"\s+", " ", m.group("mword").lower()), 0)
    half = (m.group("half") or "").lower()
    period = "am" if half.startswith(("a", "in the m")) else "pm" if half else None
    return [(hour, minute, period)]


def stated_days(text: str, today: date) -> list[tuple[str, object]]:
    """Days a sentence states: ("weekday", 0-6), ("date", (month, day)) or ("day", date)
    for today/tomorrow, leaving out those said as "not that one"."""
    out: list[tuple[str, object]] = []
    for m in WEEKDAY.finditer(text):
        if not _negated(text, m.start()):
            out.append(("weekday", [n.lower() for n in DAY_NAMES].index(m.group(1).lower())))
    for m in RELATIVE.finditer(text):
        if m.group(1).lower() == "tomorrow" and not _negated(text, m.start()):
            out.append(("day", today + timedelta(days=1)))
    for start, month, day, _has_year in _calendar_days(text):
        if not _negated(text, start):
            out.append(("date", (month, day)))
    return out


def time_fits(hour: int, minute: int, period: str | None, at_hour: int, at_minute: int) -> bool:
    """Does a spoken time name this clock time? "ten" fits 10:00 and 22:00; "11 PM" never 11:00."""
    if minute != at_minute:
        return False
    if period is None:
        return hour % 12 == at_hour % 12
    if period == "am":
        return at_hour < 12 and hour % 12 == at_hour
    return at_hour >= 12 and hour % 12 + 12 == at_hour
