"""Rule-based PII redaction for call transcripts, written for speech-to-text output.

Callers say "March fifth nineteen ninety", spell "A-S-H-R-I-T-H-A" and read numbers digit by
digit, so the rules cover spoken forms as well as written ones. Everything runs locally: no
model, no network. Limits are in docs/DECISIONS.md (D18); the short version is that a name said
without a cue ("my name is", "Mrs.", a spelling) and never repeated with one is missed.

A whole call is redacted together, so a name learned anywhere in it ("my name is Ashritha")
is removed from every turn, including the agent's read-back.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from functools import cache
from pathlib import Path

from voice_runtime.config import Deployment
from voice_runtime.config.models import PiiRedaction
from voice_runtime.safe_ids import SafeIds

PLACEHOLDERS = {
    "person_name": "[NAME]",
    "date_of_birth": "[DOB]",
    "phone_number": "[PHONE]",
    "email": "[EMAIL]",
    "address": "[ADDRESS]",
    "medical_record_number": "[MRN]",
    "insurance_id": "[INSURANCE_ID]",
    "ssn": "[SSN]",
    "credit_card": "[CARD]",
    "employee_id": "[EMPLOYEE_ID]",
}
# A letters-and-digits id with no cue gets the first of these the policy lists.
ID_DEFAULTS = ("medical_record_number", "insurance_id", "employee_id")

# -- vocabulary -------------------------------------------------------------------------------

UNITS = ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
TEENS = [
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
]
TENS = ["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
ORD_UNITS = ["first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth"]
ORD_TEENS = [
    "tenth",
    "eleventh",
    "twelfth",
    "thirteenth",
    "fourteenth",
    "fifteenth",
    "sixteenth",
    "seventeenth",
    "eighteenth",
    "nineteenth",
]
MONTHS = {
    m: i + 1
    for i, ms in enumerate(
        [
            ["january", "jan"],
            ["february", "feb"],
            ["march", "mar"],
            ["april", "apr"],
            ["may"],
            ["june", "jun"],
            ["july", "jul"],
            ["august", "aug"],
            ["september", "sept", "sep"],
            ["october", "oct"],
            ["november", "nov"],
            ["december", "dec"],
        ]
    )
    for m in ms
}
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

_UNIT = "|".join(UNITS)
_SEP = r"[\s-]+"
_MONTH = "|".join(sorted(MONTHS, key=len, reverse=True))
# Day of month: 5, 5th, fifth, twenty-first, (March) five, thirty one.
_DAY = (
    rf"(?:[12][0-9]|3[01]|0?[1-9])(?:st|nd|rd|th)?\b"
    rf"|(?:twenty{_SEP}(?:{'|'.join(ORD_UNITS)})|thirty{_SEP}first|twentieth|thirtieth"
    rf"|{'|'.join(ORD_TEENS)}|{'|'.join(ORD_UNITS)})\b"
    rf"|(?:twenty{_SEP}(?:{_UNIT})|thirty{_SEP}one|twenty|thirty|{'|'.join(TEENS)}|{_UNIT})\b"
)
_TENS_UNIT = rf"(?:{'|'.join(TENS)})(?:{_SEP}(?:{_UNIT}))?"
_OH_UNIT = rf"(?:oh|o|zero){_SEP}(?:{_UNIT})"
# Years: 1990, '90, nineteen ninety (five), nineteen oh five, two thousand (and) five,
# twenty twenty-one, twenty oh five.
_YEAR = (
    r"(?:1[89][0-9]{2}|20[0-9]{2})\b|'[0-9]{2}\b"
    rf"|nineteen{_SEP}(?:hundred|{_OH_UNIT}|{_TENS_UNIT}|{'|'.join(TEENS)})\b"
    rf"|two{_SEP}thousand(?:{_SEP}(?:and{_SEP})?(?:{_TENS_UNIT}|{'|'.join(TEENS)}|{_UNIT}))?\b"
    rf"|twenty{_SEP}(?:{_OH_UNIT}|{_TENS_UNIT}|{'|'.join(TEENS)})\b"
)

# Hyphen and its look-alikes: LLMs write dates with non-breaking hyphens (U+2011, found live).
_DASH = "\\-\u2010\u2011\u2012\u2013\u2014"

DATE_PATTERNS = [
    re.compile(
        rf"\b(?P<m>{_MONTH})\.?\s+(?:the\s+)?(?P<d>{_DAY})(?:\s*,?\s*(?:of\s+|in\s+)?(?P<y>{_YEAR}))?",
        re.I,
    ),
    re.compile(
        rf"\b(?:the\s+)?(?P<d>{_DAY})\s+(?:of\s+)?(?P<m>{_MONTH})\b(?:\s*,?\s*(?P<y>{_YEAR}))?",
        re.I,
    ),
    re.compile(
        rf"\b(?P<m>[01]?[0-9])[/.{_DASH}](?P<d>[0-3]?[0-9])[/.{_DASH}](?P<y>[0-9]{{4}}|[0-9]{{2}})\b"
    ),
    re.compile(
        rf"\b(?P<y>(?:19|20)[0-9]{{2}})[{_DASH}](?P<m>[01][0-9])[{_DASH}](?P<d>[0-3][0-9])\b"
    ),
]
DOB_CONTEXT = re.compile(r"\b(?:born|birth|birthday|dob|d\.?\s?o\.?\s?b)\b", re.I)

EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_TLD = r"(?:com|org|net|edu|gov|io|us|co|info|me|biz)"
SPOKEN_EMAIL = re.compile(
    rf"\b[\w.+-]+(?:\s+(?:dot|underscore|dash)\s+[\w+-]+)*\s+at\s+[\w-]+"
    rf"(?:(?:\s+dot\s+|\.)[\w-]+)*(?:\s+dot\s+|\.){_TLD}\b",
    re.I,
)

_STREET = (
    r"street|st|avenue|ave|road|rd|boulevard|blvd|lane|ln|drive|dr|court|ct|way|place|pl"
    r"|terrace|ter|circle|cir|parkway|pkwy|highway|hwy|square|sq|trail|trl|pike|row"
)
_NUMWORD = rf"(?:{_UNIT}|{'|'.join(TEENS)}|{'|'.join(TENS)}|hundred|thousand|oh|zero)"
_HOUSE = rf"(?:[0-9]{{1,6}}[a-z]?|{_NUMWORD}(?:[\s-]+{_NUMWORD}){{0,4}})"
_UNIT_NO = rf"(?:[0-9]+[a-z]?|[a-z]|{_NUMWORD}(?:[\s-]+{_NUMWORD}){{0,3}})"
ADDRESS = re.compile(
    rf"\b{_HOUSE}\s+(?P<name>(?:[a-z][\w'.-]*\s+){{0,3}}?[a-z][\w'.-]*)\s+(?:{_STREET})\b"
    rf"(?:\.?\s*,?\s*(?:apartment|apt|suite|ste|unit|number|#)\.?\s*#?\s*{_UNIT_NO}\b)?"
    rf"(?:\s*,\s*[a-z][a-z]+(?:\s+[a-z]+)?\s*,\s*[a-z]{{2}}(?:\s+[0-9]{{5}}(?:-[0-9]{{4}})?)?)?",
    re.I,
)
PO_BOX = re.compile(r"\bp\.?\s?o\.?\s+box\s+[0-9]+\b", re.I)
ZIP = re.compile(r"\bzip(?:\s+code)?(?:\s+is)?\s*:?\s*(?P<zip>[0-9]{5}(?:-[0-9]{4})?)\b", re.I)

SSN = re.compile(r"\b[0-9]{3}-[0-9]{2}-[0-9]{4}\b")
# Letters and digits mixed (DEMO-123456, MRN 4471-AB, XJ7Q93KL): record-style identifiers.
ALNUM_ID = re.compile(
    r"\b(?=[a-z0-9-]*[0-9][a-z0-9-]*[0-9][a-z0-9-]*[0-9])(?=[a-z0-9-]*[a-z])"
    r"[a-z0-9]+(?:-[a-z0-9]+)*\b",
    re.I,
)

MRN_CONTEXT = re.compile(
    r"\b(?:mrn|m\s?r\s?n|medical\s+record|record\s+number|chart\s+number|patient\s+id)\b", re.I
)
INSURANCE_CONTEXT = re.compile(
    r"\b(?:member|subscriber|policy|group|insurance)\s*(?:id|number|no|#)", re.I
)
EMPLOYEE_CONTEXT = re.compile(r"\b(?:employee|staff|badge)\s*(?:id|number|no|#)?\b", re.I)
SSN_CONTEXT = re.compile(r"\b(?:social(?:\s+security)?|ssn|s\s?s\s?n)\b", re.I)
CARD_CONTEXT = re.compile(r"\b(?:card\s+number|credit\s+card|debit\s+card|visa|mastercard)\b", re.I)
PHONE_CONTEXT = re.compile(
    # "last": "last four, twelve thirty four", where "four" starts the run itself (found live).
    r"\b(?:phone|number|call|reach|cell|mobile|callback|last)\b",
    re.I,
)
# One letter before spoken digits ("E nine nine nine nine nine"): a letter-prefixed id as Flux
# writes it (found live). "a" and "I" are words, not prefixes.
LETTER_PREFIX = re.compile(r"(?<![\w'\u2019])(?![ai]\b)([a-z])[\s.,-]*$", re.I)

DIGIT_WORDS = {"zero": 1, "oh": 1, "o": 1, **dict.fromkeys(UNITS, 1)}
DIGIT_WORDS |= dict.fromkeys(TEENS, 2) | dict.fromkeys(TENS, 2)
REPEATS = {"double": 2, "triple": 3}
_NUM_TOKEN = re.compile(r"[0-9]+|[a-z]+", re.I)
_NUM_GAP = re.compile(r"(?:\s*[,()+/-]\s*|\s+)+")  # or a bare "." (202.555.0143)

NAME_CUE_STRONG = re.compile(
    r"\b(?:my\s+(?:full\s+|first\s+|last\s+|middle\s+)?name\s+is|my\s+name's|name's"
    r"|(?:first|last|full|middle|maiden)\s+name\s+is|the\s+name\s+is|it's\s+under"
    r"|under\s+the\s+name(?:\s+of)?|(?:the\s+)?patient(?:'s)?\s+name\s+is|call\s+me)"
    r"[\s,:]+",
    re.I,
)
NAME_CUE_WEAK = re.compile(
    r"\b(?:this\s+is|i\s+am|i'm|i\s+have|thanks|thank\s+you|hi|hello|speaking\s+with)[\s,:]+",
    re.I,
)
HONORIFIC = re.compile(r"\b(?:mr|mrs|ms|miss|mx|dr|doctor)\.?\s+", re.I)
_WORD = re.compile(r"[a-z][a-z'-]*", re.I)
NAME_STOPWORDS = (
    frozenset(
        [
            "a",
            "an",
            "the",
            "and",
            "or",
            "but",
            "so",
            "to",
            "of",
            "in",
            "on",
            "at",
            "for",
            "from",
            "with",
            "by",
            "about",
            "as",
            "is",
            "it",
            "its",
            "it's",
            "that",
            "this",
            "these",
            "those",
            "there",
            "here",
            "i",
            "i'm",
            "i've",
            "you",
            "your",
            "yours",
            "he",
            "she",
            "they",
            "we",
            "our",
            "my",
            "me",
            "him",
            "her",
            "them",
            "his",
            "am",
            "are",
            "was",
            "were",
            "be",
            "been",
            "being",
            "have",
            "has",
            "had",
            "do",
            "does",
            "did",
            "not",
            "no",
            "yes",
            "yeah",
            "yep",
            "ok",
            "okay",
            "sure",
            "um",
            "uh",
            "hmm",
            "well",
            "just",
            "really",
            "very",
            "also",
            "too",
            "please",
            "sorry",
            "hi",
            "hello",
            "hey",
            "thanks",
            "thank",
            "good",
            "great",
            "fine",
            "calling",
            "call",
            "looking",
            "trying",
            "wondering",
            "hoping",
            "going",
            "having",
            "getting",
            "interested",
            "new",
            "patient",
            "returning",
            "existing",
            "still",
            "actually",
            "like",
            "need",
            "want",
            "would",
            "could",
            "should",
            "can",
            "will",
            "may",
            "might",
            "must",
            "let",
            "lets",
            "let's",
            "what",
            "when",
            "where",
            "who",
            "why",
            "how",
            "which",
            "if",
            "then",
            "than",
            "now",
            "today",
            "tomorrow",
            "yesterday",
            "morning",
            "afternoon",
            "evening",
            "appointment",
            "doctor",
            "nurse",
            "front",
            "desk",
            "office",
            "clinic",
            "question",
            "quick",
            "little",
            "bit",
            "one",
            "two",
            "three",
            "spelled",
            "spell",
            "that's",
            "correct",
            "right",
            "wrong",
            "name",
            "last",
            "first",
            "full",
            "middle",
            "under",
            "mister",
            "missus",
            "miss",
            # After "call me": "call me back", "call me later" (found by the Presidio work, D28).
            "back",
            "later",
            "anytime",
            "soon",
            "again",
            "after",
            "before",
            "tonight",
            "tomorrow",
            "whenever",
            "around",
        ]
    )
    | frozenset(WEEKDAYS)
    | frozenset(MONTHS)
)

# NATO-style spelling: "S as in Sam" or "S like Sam".
_SPELL_HINT = re.compile(r"\s+(?:as\s+in|like|for)\s+[a-z]+", re.I)
_SPELL_GAP = re.compile(r"[\s,.-]+")


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    entity: str


def _spoken_number(text: str) -> int | None:
    words = re.split(r"[\s-]+(?:and[\s-]+)?", text.lower().strip())
    values = {w: i + 1 for i, w in enumerate(UNITS)} | {"oh": 0, "o": 0, "zero": 0}
    values |= {w: i + 10 for i, w in enumerate(TEENS)} | {
        w: (i + 2) * 10 for i, w in enumerate(TENS)
    }
    values |= {w: i + 1 for i, w in enumerate(ORD_UNITS)}
    values |= {w: i + 10 for i, w in enumerate(ORD_TEENS)} | {"twentieth": 20, "thirtieth": 30}
    total = 0
    for w in words:
        if w not in values:
            return None
        total += values[w]
    return total


def _year(text: str | None, today: date) -> int | None:
    if not text:
        return None
    t = text.lower().strip()
    if t.isdigit():
        y = int(t)
    elif t.startswith("'"):
        y = int(t[1:])
    else:
        words = re.split(r"[\s-]+", t)
        if words[:2] == ["two", "thousand"]:
            rest = [w for w in words[2:] if w != "and"]
            return 2000 + (_spoken_number(" ".join(rest)) or 0 if rest else 0)
        century = 1900 if words[0] == "nineteen" else 2000
        rest = words[1:]
        if rest == ["hundred"]:
            return century
        n = _spoken_number(" ".join(rest))
        return None if n is None else century + n
    if y < 100:  # '90, 3/5/90
        y += 1900 if y > today.year % 100 else 2000
    return y


def _day(text: str) -> int | None:
    t = re.sub(r"(?<=[0-9])(?:st|nd|rd|th)$", "", text.lower().strip())
    return int(t) if t.isdigit() else _spoken_number(t)


def _month(text: str) -> int | None:
    t = text.lower().rstrip(".")
    return int(t) if t.isdigit() else MONTHS.get(t)


def _is_dob(m: re.Match[str], context: str, today: date) -> bool:
    """A date with a year that has already passed, or any date near a mention of birth."""
    if DOB_CONTEXT.search(context):
        return True
    year = _year(m.group("y"), today)
    if year is None:
        return False  # "Tuesday, March 4th": an appointment time, kept
    month, day = _month(m.group("m")), _day(m.group("d"))
    try:
        when = date(year, month or 1, day or 1)
    except ValueError:
        return year < today.year
    return when < today


def _norm(text: str) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", text.lower()).strip() + " "


def _digits(text: str) -> str:
    return re.sub(r"[^0-9]", "", text)


class Redactor:
    """Redacts the entities a deployment's pii_redaction policy lists.

    public: proper nouns and facts the business publishes (its name, the agent's name, staff
    names, FAQ answers, the front desk number). They aren't caller data, so they're kept.
    Identifiers matching the policy's safe_id_patterns (ticket numbers, confirmation codes) are
    kept too (D48).
    """

    def __init__(
        self,
        policy: PiiRedaction,
        *,
        public_names: Iterable[str] = (),
        public_text: Iterable[str] = (),
        today: date | None = None,
    ) -> None:
        if policy.strategy == "hash":
            raise ValueError("pii_redaction.strategy 'hash' is not supported yet")
        self.policy = policy
        self.enabled = set(policy.entities) if policy.enabled else set()
        self._public_names = {w.lower() for n in public_names for w in _WORD.findall(n)}
        self._public = _norm(" ".join(public_text))
        self._public_digits = {
            _digits(m.group())[-10:]
            for m in re.finditer(r"\+?[0-9][0-9 ().-]{6,}[0-9]", " ".join(public_text))
        }
        self._today = today or date.today()
        self.safe_ids = SafeIds.of(policy.safe_id_patterns)

    # -- public API ---------------------------------------------------------------------------

    def redact_call(self, texts: Sequence[str]) -> list[tuple[str, bool]]:
        """Each turn's (text, redacted). redacted means redaction ran, not that it found PII."""
        if not self.enabled:
            return [(t, False) for t in texts]
        names: set[str] = set()
        if "person_name" in self.enabled:
            for t in texts:
                names |= self._learn_names(t)
        out = []
        for i, t in enumerate(texts):
            previous = texts[i - 1] if i else ""
            out.append((self._apply(t, self.spans(t, names, previous)), True))
        return out

    def redact(self, text: str) -> tuple[str, bool]:
        return self.redact_call([text])[0]

    # -- detection ----------------------------------------------------------------------------

    def spans(self, text: str, names: set[str], previous: str = "") -> list[Span]:
        found: list[Span] = []
        safe = self.safe_ids.spans(text)

        def add(start: int, end: int, entity: str) -> None:
            if entity not in self.enabled or start >= end:
                return
            # The business's own ids are never redacted (D48): only what lies outside them.
            for a, b in SafeIds.outside(text, safe, start, end) if safe else [(start, end)]:
                if any(s.start < b and a < s.end for s in found):
                    continue  # an earlier, more specific rule already covers it
                found.append(Span(a, b, entity))

        def context(start: int) -> str:
            """The words just before a match. An answer at the start of a turn also gets the
            end of the previous one ("And your date of birth?" / "March fifth")."""
            near = text[max(0, start - 30) : start]
            return (previous[-60:] + " \n " + near) if start < 40 else near

        for m in EMAIL.finditer(text):
            add(m.start(), m.end(), "email")
        for m in SPOKEN_EMAIL.finditer(text):
            add(m.start(), m.end(), "email")
        for m in SSN.finditer(text):
            add(m.start(), m.end(), "ssn")
        for pattern in DATE_PATTERNS:
            for m in pattern.finditer(text):
                if _is_dob(m, context(m.start()), self._today):
                    add(m.start(), m.end(), "date_of_birth")
        for m in ADDRESS.finditer(text):
            if not self._is_public(m.group()) and not self._all_stopwords(m.group("name")):
                add(m.start(), m.end(), "address")
        for m in PO_BOX.finditer(text):
            add(m.start(), m.end(), "address")
        for m in ZIP.finditer(text):
            add(m.start("zip"), m.end("zip"), "address")
        for m in ALNUM_ID.finditer(text):
            default = next((e for e in ID_DEFAULTS if e in self.enabled), ID_DEFAULTS[0])
            entity = self._id_kind(context(m.start()), default=default)
            add(m.start(), m.end(), entity)
        for start, end in self._spelled_runs(text):
            add(start, end, "person_name")
        for start, end, n in self._number_runs(text):
            while start and text[start - 1] in "+(":
                start -= 1
            if len(_digits(text[start:end])) >= 7 and (
                _digits(text[start:end])[-10:] in self._public_digits
            ):
                continue  # the business's own number
            ctx = context(start)
            window = max(0, start - 4)
            prefix = LETTER_PREFIX.search(text[window:start]) if n >= 4 else None
            if prefix:  # a spoken record-style id, like ALNUM_ID written out
                start = window + prefix.start()
                default = next((e for e in ID_DEFAULTS if e in self.enabled), ID_DEFAULTS[0])
                entity = self._id_kind(ctx, default=default)
            else:
                entity = self._id_kind(ctx, default="")
            if not entity:
                if n >= 13 and _luhn(_digits(text[start:end])):
                    entity = "credit_card"
                elif n >= 7 or (n >= 4 and PHONE_CONTEXT.search(ctx)):
                    entity = "phone_number"
            elif n < 4:
                continue
            if entity:
                if entity not in self.enabled and "phone_number" in self.enabled:
                    entity = "phone_number"  # still removed, under the nearest enabled type
                add(start, end, entity)
        for start, end in self._name_spans(text, names):
            add(start, end, "person_name")
        return sorted(found, key=lambda s: s.start)

    def _id_kind(self, ctx: str, *, default: str) -> str:
        # The nearest cue wins: "my MRN is X and member ID Y" labels each correctly.
        best, best_at = default, -1
        for pattern, entity in (
            (SSN_CONTEXT, "ssn"),
            (CARD_CONTEXT, "credit_card"),
            (INSURANCE_CONTEXT, "insurance_id"),
            (MRN_CONTEXT, "medical_record_number"),
            (EMPLOYEE_CONTEXT, "employee_id"),
        ):
            for m in pattern.finditer(ctx):
                if m.start() > best_at:
                    best, best_at = entity, m.start()
        return best

    def _number_runs(self, text: str) -> list[tuple[int, int, int]]:
        """(start, end, digit count) of runs like "202-555-0143" or "five five five oh one"."""
        runs: list[tuple[int, int, int]] = []
        tokens = list(_NUM_TOKEN.finditer(text))
        i = 0
        while i < len(tokens):
            start = end = None
            count = 0
            j = i
            repeat = 1
            while j < len(tokens):
                tok = tokens[j]
                word = tok.group().lower()
                gap = text[tokens[j - 1].end() : tok.start()] if j > i else ""
                if j > i and gap != "." and not _NUM_GAP.fullmatch(gap):
                    break
                if word.isdigit():
                    value = len(word)
                elif word in REPEATS and j + 1 < len(tokens):
                    repeat = REPEATS[word]
                    j += 1
                    if start is None:
                        start = tok.start()
                    continue
                elif word in DIGIT_WORDS and not (word in ("o",) and count == 0):
                    value = DIGIT_WORDS[word]
                else:
                    break
                count += value * repeat
                repeat = 1
                start = tok.start() if start is None else start
                end = tok.end()
                j += 1
            has_digit_token = start is not None and any(
                t.group().isdigit() or t.group().lower() in DIGIT_WORDS for t in tokens[i:j]
            )
            if start is not None and end is not None and has_digit_token:
                runs.append((start, end, count))
            i = max(j, i + 1)
        return runs

    def _spelled_runs(self, text: str) -> list[tuple[int, int]]:
        """Names spelled letter by letter: "A-S-H-R-I-T-H-A", "p o l a", "S as in Sam, M..."."""
        runs = []
        tokens = list(re.finditer(r"(?<![\w'])[a-z](?![\w'])", text, re.I))
        i = 0
        while i < len(tokens):
            j, hinted = i, False
            while j + 1 < len(tokens):
                gap = text[tokens[j].end() : tokens[j + 1].start()]
                hint = _SPELL_HINT.match(gap)
                rest = gap[hint.end() :] if hint else gap
                if not _SPELL_GAP.fullmatch(rest):
                    break
                hinted |= bool(hint)
                j += 1
            end = tokens[j].end()
            tail = _SPELL_HINT.match(text, end)
            if tail:
                end, hinted = tail.end(), True
            if j - i + 1 >= 3 or (hinted and j > i):
                runs.append((tokens[i].start(), end))
            i = j + 1
        return runs

    def _learn_names(self, text: str) -> set[str]:
        names = set()
        for start, end in self._spelled_runs(text):
            letters = re.findall(
                r"(?<![\w'])[a-z](?![\w'])", _SPELL_HINT.sub("", text[start:end]), re.I
            )
            if len(letters) >= 2:
                names.add("".join(letters).lower())
        for start, end in self._cue_names(text):
            names |= {w.lower() for w in _WORD.findall(text[start:end])}
        return {
            n
            for n in names
            if len(n) >= 2 and n not in NAME_STOPWORDS and n not in self._public_names
        }

    def _cue_names(self, text: str) -> list[tuple[int, int]]:
        spans = []
        has_capitals = any(c.isupper() for c in text[1:])
        cues = [(m, False) for m in NAME_CUE_STRONG.finditer(text)]
        cues += [(m, True) for m in HONORIFIC.finditer(text)]
        if has_capitals:  # in an all-lowercase transcript, "this is" etc. are too noisy
            cues += [(m, True) for m in NAME_CUE_WEAK.finditer(text)]
        for cue, needs_capital in cues:
            pos, start, end = cue.end(), None, None
            for _ in range(3):
                w = _WORD.match(text, pos)
                if not w or w.group().lower().strip("'-") in NAME_STOPWORDS:
                    break
                if (needs_capital and has_capitals) and not w.group()[0].isupper():
                    break
                if w.group().lower() in self._public_names:
                    break
                start = w.start() if start is None else start
                end = w.end()
                gap = re.match(r"[ ]+", text[w.end() :])
                if not gap:
                    break
                pos = w.end() + gap.end()
            if start is not None and end is not None:
                spans.append((start, end))
        return spans

    def _name_spans(self, text: str, names: set[str]) -> list[tuple[int, int]]:
        spans = self._cue_names(text)
        if names:
            alternation = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
            spans += [
                (m.start(), m.end())
                for m in re.finditer(rf"(?<![\w'])(?:{alternation})(?:'s)?(?![\w'])", text, re.I)
            ]
        return spans

    def _is_public(self, text: str) -> bool:
        return _norm(text) in self._public

    def _all_stopwords(self, text: str) -> bool:
        return any(w.lower() in NAME_STOPWORDS for w in _WORD.findall(text))

    # -- output -------------------------------------------------------------------------------

    def _apply(self, text: str, spans: list[Span]) -> str:
        merged: list[Span] = []
        for s in spans:
            prev = merged[-1] if merged else None
            if prev and prev.entity == s.entity and text[prev.end : s.start].strip(" ,") == "":
                merged[-1] = Span(prev.start, s.end, s.entity)
            else:
                merged.append(s)
        out, pos = [], 0
        for s in merged:
            out.append(text[pos : s.start])
            if self.policy.strategy == "mask":
                out.append(PLACEHOLDERS[s.entity])
            pos = s.end
        out.append(text[pos:])
        result = "".join(out)
        if self.policy.strategy == "remove":
            result = re.sub(r"\s+([,.?!])", r"\1", re.sub(r"[ \t]{2,}", " ", result)).strip()
        return result


def _luhn(number: str) -> bool:
    if not 13 <= len(number) <= 19:
        return False
    total = 0
    for i, ch in enumerate(reversed(number)):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


@cache
def knowledge_texts(paths: tuple[str, ...]) -> list[str]:
    """The text of a deployment's knowledge docs (D40): the business's own words, not PHI."""
    texts = []
    for path in paths:
        body = Path(path).read_text(encoding="utf-8").split("\n---\n", 1)[-1]
        texts += [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
    return texts


def redactor_for(d: Deployment, today: date | None = None) -> Redactor:
    public_names = [d.customer.name, d.agent.persona_name, *(d.providers.stt.keywords or [])]
    faqs = (d.knowledge.faqs if d.knowledge else None) or []
    faq_text = [f.answer for f in faqs] + [f.question for f in faqs]
    faq_text += knowledge_texts(tuple((d.knowledge.docs if d.knowledge else None) or []))
    # Capitalized words in the business's own FAQ and docs: Aetna, Medicare, Maple Grove...
    public_names += [w for t in faq_text for w in re.findall(r"\b[A-Z][a-z]+\b", t)]
    public_text = [*faq_text, d.customer.name, d.escalation.handoff_number]
    return Redactor(
        d.pii_redaction, public_names=public_names, public_text=public_text, today=today
    )
