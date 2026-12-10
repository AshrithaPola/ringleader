"""The booking path's rules in code, not the prompt (found live, 2026-12-08: gpt-oss read a slot
back without choosing it, and verified with a misheard surname over the caller's spelling).

- render: a node's read-back line, filled from the items the caller chose (the gateway's own
  data), so the date, time and provider spoken are never the model's words.
- confirmed: is the caller's latest reply a clear yes? The tools a node lists under `confirm`
  only run after one.
- prefer_spelling: a name the caller spelled letter by letter beats the one the LLM heard.
"""

import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from difflib import SequenceMatcher
from typing import Any
from zoneinfo import ZoneInfo

from voice_runtime.hours import DAY_NAMES, spoken_time

FIELD = re.compile(r"\{([a-z_]+)\.([a-z_]+)(?::(date|time))?\}")


class ReadbackError(ValueError):
    """A read-back can't be said: nothing chosen yet, or the item lacks the field."""


def fields(template: str) -> list[tuple[str, str, str | None]]:
    """(list, field, format) for each placeholder, for the config loader's checks."""
    return [(m.group(1), m.group(2), m.group(3)) for m in FIELD.finditer(template)]


def render(template: str, chosen: Mapping[str, Mapping[str, Any]], tz: str) -> str:
    """Fill `{list.field}`, `{list.field:date}`, `{list.field:time}` from the chosen items."""

    def fill(m: re.Match[str]) -> str:
        item = chosen.get(m.group(1))
        if item is None:
            raise ReadbackError(f"nothing chosen from {m.group(1)!r}")
        value = item.get(m.group(2))
        if value in (None, ""):
            raise ReadbackError(f"the chosen {m.group(1)} item has no {m.group(2)!r}")
        if m.group(3) is None:
            return str(value)
        when = datetime.fromisoformat(str(value)).astimezone(ZoneInfo(tz))
        if m.group(3) == "time":
            return spoken_time(f"{when:%H:%M}")
        return spoken_day(when)

    return FIELD.sub(fill, template)


def spoken_day(when: date) -> str:
    """A day as the read-back and the runtime's offers say it: "Tuesday, March 5th"."""
    suffix = "th" if 11 <= when.day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(when.day % 10, "th")
    return f"{DAY_NAMES[when.weekday()]}, {when:%B} {when.day}{suffix}"


def offer_line(items: Iterable[Mapping[str, Any]], field: str, tz: str) -> str:
    """The runtime's own offer of found times (D63), from the items' `field`, grouped by day:
    "On Tuesday, March 5th, I have 10:00 AM, 11:00 AM or 2:00 PM. Which works best for you?" """
    days: dict[date, list[str]] = {}
    for item in items:
        when = datetime.fromisoformat(str(item[field])).astimezone(ZoneInfo(tz))
        days.setdefault(when.date(), []).append(spoken_time(f"{when:%H:%M}"))
    parts = []
    for i, (day, times) in enumerate(sorted(days.items())):
        listed = times[0] if len(times) == 1 else f"{', '.join(times[:-1])} or {times[-1]}"
        parts.append(f"{'On' if i == 0 else 'on'} {spoken_day(day)}, {'I have ' if i == 0 else ''}"
                     f"{listed}")  # fmt: skip
    return "; ".join(parts) + ". Which works best for you?"


def nearest_line(asked: date, part: str | None, days: list[date]) -> str:
    """The runtime's line when the named day has nothing open (D74): "There's nothing open on
    Friday, March 8th. The nearest days with openings are Tuesday, March 5th and Monday,
    March 11th. Would one of those work?" """
    when = f"{spoken_day(asked)}{f' in the {part}' if part else ''}"
    if len(days) == 1:
        return (f"There's nothing open on {when}. The nearest day with openings is "
                f"{spoken_day(days[0])}. Would that work?")  # fmt: skip
    listed = ", ".join(spoken_day(d) for d in days[:-1]) + f" and {spoken_day(days[-1])}"
    return (f"There's nothing open on {when}. The nearest days with openings are {listed}. "
            "Would one of those work?")  # fmt: skip


YES = re.compile(
    r"\b(?:yes|yeah|yep|yup|ya|correct|right|sure|ok|okay|absolutely|definitely|perfect"
    r"|please do|go ahead|sounds good|that works|works for me|book it|do it|confirm(?:ed)?)\b",
    re.I,
)
NO = re.compile(
    r"\b(?:no|nope|nah|not|don't|dont|wait|hold on|actually|instead|different|change|cancel"
    r"|wrong|later|hmm|um|uh)\b",
    re.I,
)


def confirmed(reply: str) -> bool:
    """A clear yes: an affirmative and nothing that takes it back ("yes, but actually...")."""
    return bool(YES.search(reply)) and not NO.search(reply)


# What a yes to a read-back is padded with, and says nothing more: "Yes please, book it, thank
# you so much." What's left after these and the yes itself decides whether it's only a yes.
COURTESY = re.compile(
    r"\b(?:please|thank you|thanks|so much|very much|great|perfect|lovely|wonderful|awesome"
    r"|fine|good|that's|thats|that|this|it|one|is|sounds|works|for me|go ahead|and|then|let's"
    r"|lets|book|do|yes|yeah|yep|yup|ya|ok|okay|sure|right|correct|absolutely|definitely"
    r"|confirm(?:ed)?|the|appointment|slot|time|me|in|oh|alright|all right)\b",
    re.I,
)
ONLY_YES_LEFT = 2  # words left over that still leave it only a yes ("Yes, that one, Ava.")


def only_yes(reply: str) -> bool:
    """A clear yes to a read-back and nothing else: no question, no take-back, no reason or
    change carried along (D77). Politeness doesn't count: "Yes. Book it.", "Yes please, go
    ahead and book that for me, thank you so much." A yes that carries more ("yes, and it's
    for my knee") is left to the LLM."""
    if reply.rstrip().endswith("?") or not confirmed(reply):
        return False
    rest = COURTESY.sub(" ", reply)
    return len(re.findall(r"[A-Za-z']+", rest)) <= ONLY_YES_LEFT


# Three or more single letters in a row: "t e s t w e l l", "J-O-R-D-A-N", "T, E, S, T".
SPELLED = re.compile(r"(?<![A-Za-z])(?:[A-Za-z](?:[\s,.\-]+|$)){3,}")
SIMILAR = 0.6  # how close a heard word must be to a spelled one to be the same word, misheard


LETTER = re.compile(r"([A-Za-z])([\s,.\-]*)")


def spelled_words(texts: Iterable[str]) -> list[str]:
    """Every word the caller spelled letter by letter, in order, lowercased. Where letters are
    spaced and a comma or full stop comes between them, that ends a word ("J O R D A N,
    T E S T W E L L" is two); letters all separated by commas are one ("T, E, S, T")."""
    words = []
    for text in texts:
        for m in SPELLED.finditer(text):
            pairs = LETTER.findall(m.group())
            strong = [bool(re.search(r"[,.]", sep)) for _, sep in pairs[:-1]]
            split = any(strong) and not all(strong)  # mixed: the strong separators end words
            word = ""
            for i, (letter, _) in enumerate(pairs):
                word += letter
                if split and i < len(strong) and strong[i]:
                    words.append(word.lower())
                    word = ""
            words.append(word.lower())
    return [w for w in words if len(w) >= 3]


def prefer_spelling(name: str, texts: Iterable[str]) -> str:
    """`name` with each word replaced by the caller's spelling of it, where one is close enough
    to be the same word misheard ("Tesswell" -> "Testwell"). The latest spelling wins."""
    spelled = spelled_words(texts)
    if not spelled:
        return name
    out = []
    for word in name.split():
        same = [c for c in spelled if _same_word(word.lower(), c)]
        if same and same[-1] != word.lower():  # the latest spelling: a correction replaces one
            out.append(same[-1].capitalize())
        else:
            out.append(word)
    return " ".join(out)


def _same_word(heard: str, spelled: str) -> bool:
    """The same word, misheard: close in letters and in length."""
    if abs(len(heard) - len(spelled)) > max(2, len(heard) // 2):
        return False
    return SequenceMatcher(None, heard, spelled).ratio() >= SIMILAR


# -- the caller naming one of the offered times (D60) ------------------------------------------

HOUR_WORDS = {w: i for i, w in enumerate(
    ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
     "twelve"], start=1)}  # fmt: skip
MINUTE_WORDS = {"o'clock": 0, "oclock": 0, "fifteen": 15, "thirty": 30, "forty five": 45,
                "forty-five": 45}  # fmt: skip
SPOKEN_TIME = re.compile(
    r"\b(?:(?P<num>\d{1,2})(?::(?P<min>\d{2}))?(?![\d:])|(?P<word>"
    + "|".join(HOUR_WORDS)
    + r"|noon|midday)(?![a-z]))"
    r"(?:\s+(?P<mword>o'?clock|fifteen|thirty|forty[\s-]five))?"
    r"(?:\s*(?P<half>a\.?\s?m\b\.?|p\.?\s?m\b\.?|in the morning|in the afternoon|in the evening))?"
    r"(?!\s*(?:st|nd|rd|th)\b)",
    re.I,
)
# Before a time in its clause, these mean "not that one": "not ten", "anything but eleven".
NOT_THIS = re.compile(r"\b(?:not|no|except|but|instead of|rather than|other than|besides)\b|n't\b",
                      re.I)  # fmt: skip
# The caller is asking, or looking for something else: leave the choice to the conversation.
STILL_LOOKING = re.compile(
    r"\?|\b(?:anything|earlier|later|other|else|different|any|what|which|do you have|is there"
    r"|are there|can i|could i)\b",
    re.I,
)
# "Wait no the afternoon one": speech-to-text often drops the commas, and a "no" followed by
# what the caller does want is a correction, not a negation of it. It ends the clause (D77).
NO_THEN = r"\bno\b(?=\s+(?:the|that|this|i|i'm|make|it's|let's|actually|sorry)\b)"
CLAUSE_END = re.compile(rf"[.;!,]|\band\b|\bbut\b|{NO_THEN}", re.I)


def named_times(text: str) -> list[tuple[int, int, str | None]]:
    """The times a caller names, as (hour 1-12 or 0-23, minute, "am"/"pm"/None), leaving out
    any said as "not that one". "The ten o'clock" -> (10, 0, None); "2 PM" -> (2, 0, "pm")."""
    text = text.replace("\u2019", "'")
    out: list[tuple[int, int, str | None]] = []
    for m in SPOKEN_TIME.finditer(text):
        clause = CLAUSE_END.split(text[: m.start()])[-1]
        if NOT_THIS.search(clause):
            continue
        if m.group("word") in ("noon", "midday"):
            out.append((12, 0, "pm"))
            continue
        word = (m.group("word") or "").lower()
        if word == "one" and not (
            m.group("mword") or m.group("half") or re.search(r"\bat\s+$", text[: m.start()], re.I)
        ):
            continue  # "the afternoon one" is a pronoun, not 1:00  # fmt: skip
        hour = int(m.group("num")) if m.group("num") else HOUR_WORDS[word]
        if hour > 23:
            continue
        minute = int(m.group("min")) if m.group("min") else 0
        if m.group("mword"):
            minute = MINUTE_WORDS[re.sub(r"\s+", " ", m.group("mword").lower())]
        half = (m.group("half") or "").lower()
        out.append((hour, minute, "am" if half.startswith(("a", "in the m")) else
                    "pm" if half else None))  # fmt: skip
    return out


# Parts of the day as the gateway's search defines them (morning before 12:00, afternoon until
# 17:00, evening after), in local hours.
PARTS = {"morning": (0, 12), "afternoon": (12, 17), "evening": (17, 24)}
PART_OF_DAY = re.compile(r"\b(morning|afternoon|evening)\b", re.I)


def _part_of_day(text: str) -> str | None:
    """The one part of the day a reply names and doesn't take back, or None."""
    named = {m.group(1).lower() for m in PART_OF_DAY.finditer(text)
             if not NOT_THIS.search(CLAUSE_END.split(text[: m.start()])[-1])}  # fmt: skip
    return named.pop() if len(named) == 1 else None


def match_time(
    text: str, items: Mapping[str, Mapping[str, Any]], field: str, tz: str
) -> str | None:
    """The one offered item whose local time (and weekday, if one is named) the caller names,
    or None: nothing named, a question or a search for something else, or more than one fits.
    With no time named, a part of the day ("the afternoon one") picks the only offered item in
    it (D63)."""
    if STILL_LOOKING.search(text):
        return None
    times = named_times(text)
    part = None if times else _part_of_day(text)
    if not times and part is None:
        return None
    days = {i for i, name in enumerate(DAY_NAMES) if re.search(rf"\b{name}\b", text, re.I)}
    found = set()
    for item_id, item in items.items():
        value = item.get(field)
        if not value:
            continue
        when = datetime.fromisoformat(str(value)).astimezone(ZoneInfo(tz))
        if days and when.weekday() not in days:
            continue
        if part is not None:  # "the afternoon one": the only offered item in that part of day
            if PARTS[part][0] <= when.hour < PARTS[part][1]:
                found.add(item_id)
            continue
        for hour, minute, half in times:
            if minute != when.minute:
                continue
            if half is None:  # "ten": 10:00 or 22:00, whichever was offered
                fits = hour % 12 == when.hour % 12
            elif half == "am":
                fits = when.hour < 12 and hour % 12 == when.hour
            else:  # "11 PM" never fits an 11 AM slot
                fits = when.hour >= 12 and hour % 12 + 12 == when.hour
            if fits:
                found.add(item_id)
    return found.pop() if len(found) == 1 else None
