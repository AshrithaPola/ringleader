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
from datetime import datetime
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
        day = when.day
        suffix = "th" if 11 <= day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
        return f"{DAY_NAMES[when.weekday()]}, {when:%B} {day}{suffix}"

    return FIELD.sub(fill, template)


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
