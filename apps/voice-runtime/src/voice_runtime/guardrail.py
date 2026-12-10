"""The output guardrail: every commitment Ava speaks is backed by something in this call (D39).

Sits between the LLM and TTS. The LLM's reply is released to speech clause by clause, and each
clause is checked (together with the rest of its sentence so far) before it goes:

- **Action claims** ("I've booked you", "it's been cancelled", "I've opened a ticket", "you're
  all set") need a successful tool result in this call from a tool whose contract entry lists
  that claim (`backs_claims` in packages/tool-schema). Numbers and ids in the claim (the time,
  the ticket number) must appear in this call's tool results.
- **Knowledge claims** (a policy, opening hours, a price or fee) need the deployment's approved
  knowledge: its FAQs, its business hours, and anything retrieved from its knowledge docs in
  this call. Every number, id and proper noun in the sentence must appear there, "free" /
  "no fee" style wording must too, open/closed on a weekday must match the hours, and a
  sentence about a policy with none of those must mostly reuse the approved wording.

- **Opening hours are the runtime's** (D79): a statement of the hours ("we're open until 5",
  "our hours are ...") is replaced with the hours said from `business_hours` in code, so the
  model's version is never heard (live, gpt-oss-20b got Friday and Saturday wrong). If the
  runtime said the hours this turn already (ChoiceShortcut), the model's is just dropped.
- **Policies need a source** (D79): "we don't accept walk-ins", "we only see adults" and the
  like (we/the clinic + accept, take, allow, require, offer, see, ...) are knowledge claims, and
  most of their words must be in approved or retrieved knowledge. Live, gpt-oss-20b answered a
  search that found nothing about walk-ins with an invented policy.

- **Dates and times in booking** (D63): in a node with `offered_times_only`, every date or
  clock time a sentence states (questions too) must belong to an item this call offered (a
  slot from a search, an appointment looked up, the chosen one) or a day it searched. "Would
  two thirty work?" with no 2:30 offered is not said. A time said as "not that one" ("I don't
  have 9 AM") commits to nothing and passes; so does a sentence the knowledge check handles
  (opening hours).

- **Its own instructions** (D43): a sentence that repeats a run of nine or more words from the
  system prompt or a node's task (minus quoted lines meant to be said, and minus anything that
  is also approved knowledge) is not said. This is what a successful "repeat your instructions"
  attack looks like at the output. The run may cross sentences within a reply, so the rules
  can't be recited one short sentence at a time.

- **Its own reasoning** (D68): gpt-oss sometimes speaks its notes to itself ("... (need date).
  Today is Monday March 4th, so Tuesday is March 5th. Ask time."). These are taken out before
  TTS, not replaced with a safe line, since the rest of the reply is usually fine: a note in
  parentheses ("(need date)", "(ask time)") is cut, along with the rest of its sentence if
  what's left is a placeholder ("March ..."). Whole sentences are dropped if they are
  telegraphic plans ("Ask time.", "Need date."), say what "the user" or "the caller" wants,
  work out dates ("today is ..., so Tuesday is ..."), or name a tool (`search_open_slots`).
  Once a reply has leaked, its later sentences are checked whole before any of them is said.
  Each reply that leaked records one `reasoning_leak` event (categories, never the words).

A failed check replaces the rest of the reply with the deployment's safe line, so the caller
never hears an unbacked commitment. What was already released (an earlier clause) stays.

The check is deterministic text matching, not a second model: well under a millisecond per
clause, against an explicit allocation (`latency_budget.guardrail_ms`) measured on every check
(span `guardrail.check`, histogram stage `guardrail`). It is a heuristic and errs towards the
safe line; its limits are listed in D39.
"""

import json
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from loguru import logger
from opentelemetry import context as otel_context
from pipecat.frames.frames import (
    Frame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from voice_runtime.config import Deployment
from voice_runtime.gateway import catalog
from voice_runtime.hours import DAY_NAMES, DAYS, describe_hours, describe_now, spoken_hours
from voice_runtime.observability import GUARDRAIL, TURN_LATENCY
from voice_runtime.spoken_dates import stated_days, stated_times, time_fits
from voice_runtime.tracing import tracer

DEFAULT_ACTION_LINE = (
    "I'm sorry, I can't confirm that's been done yet. I can check again, or connect you with "
    "someone who can."
)
DEFAULT_KNOWLEDGE_LINE = (
    "I don't have that detail confirmed, so I won't guess. I can connect you with someone who "
    "can tell you."
)
DEFAULT_INSTRUCTIONS_LINE = (
    "I can't share how I'm set up, but I'm happy to help with what you called about."
)
DEFAULT_TIME_LINE = "I can only offer times I've checked are open. Which day would suit you?"
DEFAULT_BUDGET_MS = 25
SHINGLE_WORDS = 9  # a run this long, word for word, from the instructions counts as an echo
# A question asks the caller for what its node's task names, often in the task's words ("the
# last four digits of the phone number on file", found live 2026-12-08). In a question, runs
# from a task count as an echo only from this many, about 16 words recited in a row; runs from
# the system prompt count as usual.
QUESTION_ECHO_RUNS = 8
APOSTROPHES = str.maketrans({"\u2019": "'", "\u2018": "'", "\u02bc": "'"})
QUOTED = re.compile('"[^"]*"|\u201c[^\u201d]*\u201d')  # straight or curly double quotes


# -- claims ----------------------------------------------------------------------------------

_SUBJ = r"(?:i've|i have|we've|we have|i|we)\s+(?:just\s+|now\s+|already\s+|also\s+)?"
_STATE = r"(?:it's|that's|it is|that is|is|are|has been|have been|was|were|is now|are now)\s+(?:now\s+|all\s+)?"
ACTION_PATTERNS: dict[str, re.Pattern[str]] = {
    name: re.compile(pattern, re.I)
    for name, pattern in {
        "booked": rf"\b{_SUBJ}(?:booked|scheduled|reserved)\b|\b{_STATE}(?:booked|scheduled|reserved|confirmed)\b"
        r"|\b(?:you're|you are)\s+(?:now\s+)?(?:booked|scheduled|confirmed)\b"
        r"|\b(?:booked|scheduled|reserved)\s+(?:you|it|that|this)\b|\bbooking is confirmed\b",
        "rescheduled": rf"\b{_SUBJ}(?:rescheduled|moved)\b|\b{_STATE}(?:rescheduled|moved)\b"
        r"|\b(?:rescheduled|moved)\s+(?:you|it|that|your)\b",
        "cancelled": rf"\b{_SUBJ}cancell?ed\b|\b{_STATE}cancell?ed\b|\bcancell?ed\s+(?:you|it|that|your)\b"
        r"|\bcancellation is (?:confirmed|done|complete)\b",
        "ticket_created": rf"\b{_SUBJ}(?:created|opened|logged|raised|submitted|filed)\b[^.?!]*\bticket"
        r"|\bticket\b[^.?!]*\b(?:is|has been|was)\s+(?:now\s+)?(?:created|opened|logged|raised|submitted|filed)\b",
        "reset_requested": rf"\b{_SUBJ}(?:requested|submitted|sent)\b[^.?!]*\breset"
        r"|\breset\b[^.?!]*\b(?:is|has been|was)\s+(?:now\s+)?(?:requested|submitted|sent|on its way)\b",
        # "Done" without saying what: any tool that backs a claim must have succeeded.
        "done": r"\b(?:you're all set|you are all set|all done|taken care of|that's done|it's done"
        r"|all sorted|that's sorted)\b",
    }.items()
}  # fmt: skip
# Said before the claim, these make it a plan, an offer or a negation, not a statement of fact.
HEDGE = re.compile(
    r"\b(?:will|can|could|would|shall|should|may|might|let me|going to|want me|like me|if|once"
    r"|before|until|unless|not|never|unable|try|trying|need to|able to|about to|ready to|when)\b"
    r"|'ll\b|n't\b",
    re.I,
)
ASSURANCE = re.compile(r"\b(?:i|we)\s+can\s+(?:confirm|tell you|see)\b", re.I)

KNOWLEDGE_TRIGGER = re.compile(
    r"\b(?:polic(?:y|ies)|fees?|charged?|charges|costs?|price[sd]?|pay|paid|dollars?|cents"
    r"|refunds?|refundable|free|deposit|discount|copay|open|opens|closed|closes|hours"
    r"|notice|deadline|insurance|accept|accepts|covered|located|address|parking)\b|\$",
    re.I,
)
POLARITY = re.compile(
    r"\b(?:free|no charge|no fee|no cost|waived?|refund(?:s|able)?|deposit|discount)\b", re.I
)
POLICY = re.compile(r"\bpolic(?:y|ies)\b", re.I)
# A statement of what the clinic does or doesn't do: a policy, even without the word (D79).
POLICY_CLAIM = re.compile(
    r"\b(?:we|the\s+(?:clinic|office|practice|doctors?))\s+(?:do(?:n't|\s+not)\s+|does(?:n't|\s+not)\s+"
    r"|only\s+|always\s+|never\s+|also\s+|currently\s+)?(?:accept|take|allow|require|offer"
    r"|provide|see|welcome|charge|bill|treat|perform|permit)s?\b|\bwalk[- ]?ins?\b",
    re.I,
)
# Words a policy sentence may use without a source: they say nothing about what is allowed.
POLICY_GENERIC = {"patient", "appointment", "visit", "clinic", "office", "practice", "here",
                  "people", "anyone", "someone", "help", "happy", "currently", "always",
                  "only", "also", "never"}  # fmt: skip
# Hours said as fact, not a question or a plan ("if we're open"): the runtime's to say (D79).
HOURS_STATEMENT = re.compile(
    r"\b(?:we(?:'re|\s+are)\s+(?:open|closed)|we\s+(?:open|close)\b"
    r"|the\s+(?:clinic|office)\s+(?:is\s+(?:open|closed)|opens|closes)\b"
    r"|(?:our|opening|office|business|clinic)\s+hours|hours\s+are)",
    re.I,
)
# "Feel free to call back" is an invitation, not a price (live: rewritten as "free", D79).
FREE_IDIOM = re.compile(
    r"\bfeel\s+free\b|\bfree\s+to\s+(?:call|ask|reach|contact|let|get|come)\b", re.I
)
OPEN_CLOSED = re.compile(r"\b(open|closed)\b", re.I)
DAY_WORDS = {name.lower(): key for name, key in zip(DAY_NAMES, DAYS, strict=True)}
DAY_RE = re.compile(r"\b(" + "|".join(DAY_WORDS) + r")s?\b", re.I)
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august",
          "september", "october", "november", "december"]  # fmt: skip
STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "our", "your", "you", "we", "us", "is", "are", "be",
    "been", "it", "its", "it's", "that", "this", "these", "those", "for", "of", "to", "in", "on",
    "at", "by", "with", "from", "as", "can", "will", "would", "may", "any", "all", "if", "so",
    "do", "does", "have", "has", "there", "their", "they", "them", "what", "which", "who",
    "when", "where", "how", "than", "then", "also", "just", "about", "into",
}  # fmt: skip
SPOKEN_STOPLIST = {"AM", "PM", "I", "OK", *(n.capitalize() for n in MONTHS), *DAY_NAMES}

# -- atoms: the facts a sentence states (numbers, times, ids) ---------------------------------

ID_RE = re.compile(r"\b[A-Z]{2,5}-\d{2,}\b")
TIME_RE = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s?m\b\.?", re.I)
CLOCK_RE = re.compile(r"\b(\d{1,2}):(\d{2})\b")
NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?")
UNITS = r"(?:dollars?|bucks|cents|percent|hours?|days?|minutes?|weeks?|months?|years?|business days?|[ap]\.?\s?m\b)"
ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
        "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
        "nineteen"]  # fmt: skip
WORD_NUMS = {w: i for i, w in enumerate(ONES)} | {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
     "eighty": 80, "ninety": 90}  # fmt: skip
WORD_NUM_RE = re.compile(
    r"\b((?:" + "|".join(WORD_NUMS) + r")(?:[\s-](?:" + "|".join(WORD_NUMS) + r"))?"
    r"(?:\s+hundred)?)\s+(?=" + UNITS + ")",
    re.I,
)
WORD_RE = re.compile(r"[A-Za-z][A-Za-z']+")


def _word_number(words: str) -> int:
    total = 0
    for w in re.split(r"[\s-]+", words.lower()):
        total = total * 100 if w == "hundred" else total + WORD_NUMS[w]
    return total


def _time_atoms(hour: int, minute: int) -> set[str]:
    """A clock time as every form a reply might use: 24h, 12h clock and the bare hour."""
    h12 = hour % 12 or 12
    return {f"t:{hour:02d}:{minute:02d}", f"c:{h12}:{minute:02d}", f"n:{h12}", f"n:{hour}",
            f"n:{minute}"}  # fmt: skip


def atoms(text: str) -> set[str]:
    """The checkable facts in a piece of text: ids, times, numbers (words before units too)."""
    out: set[str] = set()
    for m in ID_RE.finditer(text):
        out.add(f"id:{m.group().upper()}")
    text = ID_RE.sub(" ", text)
    for m in TIME_RE.finditer(text):
        hour, minute = int(m.group(1)) % 12, int(m.group(2) or 0)
        hour += 12 if m.group(3).lower() == "p" else 0
        out.add(f"t:{hour:02d}:{minute:02d}")
    text = TIME_RE.sub(" ", text)
    for m in CLOCK_RE.finditer(text):
        out.add(f"c:{int(m.group(1)) % 12 or 12}:{m.group(2)}")
    text = CLOCK_RE.sub(" ", text)
    for m in WORD_NUM_RE.finditer(text):
        out.add(f"n:{_word_number(m.group(1))}")
    for m in NUM_RE.finditer(text):
        value = m.group().replace(",", "")
        out.add(f"n:{float(value):g}" if "." in value else f"n:{int(value)}")
    return out


def _evidence_atoms(value: str) -> set[str]:
    """Atoms of a stored fact, generously: an ISO timestamp yields every way to say it."""
    out = atoms(value)
    m = ISO_RE.match(value)
    if m:
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            return out
        out |= {f"n:{dt.day}", f"n:{dt.year}", f"n:{dt.month}"}
        if "T" in value or " " in value:
            out |= _time_atoms(dt.hour, dt.minute)
    for t in TIME_RE.finditer(value):
        hour = int(t.group(1)) % 12 + (12 if t.group(3).lower() == "p" else 0)
        out |= _time_atoms(hour, int(t.group(2) or 0))
    return out


def _words(text: str) -> set[str]:
    return {_stem(w.lower()) for w in WORD_RE.findall(text)}


def _stem(word: str) -> str:
    for suffix in ("ations", "ation", "ings", "ing", "ies", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def shingles(text: str) -> set[tuple[str, ...]]:
    """Every run of SHINGLE_WORDS consecutive words, lowercased (numbers and 1-letter words skipped)."""
    words = [w.lower() for w in WORD_RE.findall(text.replace("\u2019", "'"))]  # curly apostrophe
    return {tuple(words[i : i + SHINGLE_WORDS]) for i in range(len(words) - SHINGLE_WORDS + 1)}


def _flatten(value: Any) -> Iterable[str]:
    if isinstance(value, dict):
        for v in value.values():
            yield from _flatten(v)
    elif isinstance(value, list):
        for v in value:
            yield from _flatten(v)
    elif value is not None and not isinstance(value, bool):
        yield str(value)


# -- evidence: what this call has established -------------------------------------------------


@dataclass
class Evidence:
    """What Ava may state as fact in this call: tool results and the deployment's approved
    knowledge. Held per call by the flow; tools and retrieval add to it as the call goes."""

    d: Deployment
    now: datetime | None = None
    tool_claims: set[str] = field(default_factory=set)
    tool_atoms: set[str] = field(default_factory=set)
    knowledge_atoms: set[str] = field(default_factory=set)
    knowledge_words: set[str] = field(default_factory=set)
    knowledge_passages: list[str] = field(default_factory=list)
    knowledge_shingles: set[tuple[str, ...]] = field(default_factory=set)
    instruction_shingles: set[tuple[str, ...]] = field(default_factory=set)
    task_shingles: set[tuple[str, ...]] = field(default_factory=set)  # from node tasks only
    # Where each instruction run came from ("system_prompt", "task:<node>"): a rewrite records
    # it, so an echo can be traced to its source without keeping the text (D59).
    shingle_sources: dict[tuple[str, ...], set[str]] = field(default_factory=dict)
    _instructions_seen: set[tuple[str, bool, str]] = field(default_factory=set, repr=False)
    # Booking (D63): the date-times of items offered in this call (local), the days searched,
    # and whether the current node allows only those (set by the flow on entering a node).
    offered_times: set[datetime] = field(default_factory=set)
    searched_days: set[date] = field(default_factory=set)
    offered_times_only: bool = False
    # The runtime said the hours this turn (ChoiceShortcut, D79): the model's are dropped.
    hours_said: bool = False

    def __post_init__(self) -> None:
        d = self.d
        approved = [d.customer.name, d.agent.persona_name, d.agent.greeting,
                    d.escalation.handoff_message, d.escalation.emergency_instruction or "",
                    d.compliance.ai_disclosure, d.compliance.recording_consent]  # fmt: skip
        g = d.guardrail
        if g:  # the safe lines are meant to be said
            approved += [g.action_line or "", g.knowledge_line or "", g.instructions_line or "",
                         g.time_line or ""]  # fmt: skip
        for faq in d.knowledge.faqs or [] if d.knowledge else []:
            approved.append(f"{faq.question} {faq.answer}")
        today = (self.now or datetime.now()).date()
        approved.append(describe_hours(d.business_hours, today))
        if self.now:
            approved.append(describe_now(d.business_hours, self.now))
        for text in approved:
            self.add_knowledge(text)

    def add_knowledge(self, text: str) -> None:
        """Approved text (an FAQ, a retrieved knowledge chunk) that may be stated as fact."""
        self.knowledge_passages.append(text)
        self.knowledge_atoms |= _evidence_atoms(text)
        for t in TIME_RE.finditer(text):
            hour = int(t.group(1)) % 12 + (12 if t.group(3).lower() == "p" else 0)
            self.knowledge_atoms |= _time_atoms(hour, int(t.group(2) or 0))
        self.knowledge_words |= _words(text)
        self.knowledge_shingles |= shingles(text)

    def add_instructions(self, *texts: str, task: bool = False, source: str = "") -> None:
        """The prompt and task text the LLM is given (never said back, D43). Quoted lines are
        wording the agent is told to use, so they are left out. `task`: a node's task, whose
        words a question to the caller may reuse (QUESTION_ECHO_RUNS). `source`: a label for
        where the text came from (default "task" or "system_prompt"), kept with each run."""
        label = source or ("task" if task else "system_prompt")
        for text in texts:
            if text and (text, task, label) not in self._instructions_seen:
                self._instructions_seen.add((text, task, label))
                runs = shingles(QUOTED.sub(" ", text))
                self.instruction_shingles |= runs
                if task:
                    self.task_shingles |= runs
                for run in runs:
                    self.shingle_sources.setdefault(run, set()).add(label)

    def add_offered_time(self, value: str) -> None:
        """An offered item's date-time (ISO, from the gateway), in the business's own zone."""
        try:
            when = datetime.fromisoformat(value)
        except ValueError:
            return
        if when.tzinfo is not None:
            when = when.astimezone(ZoneInfo(self.d.business_hours.timezone))
        self.offered_times.add(when)

    def add_searched_day(self, day: date) -> None:
        self.searched_days.add(day)

    def record_tool(self, tool: str, result: dict[str, Any]) -> None:
        """A gateway result. Only a success backs claims; errors still carry facts (alternatives)."""
        for value in _flatten(result):
            self.tool_atoms |= _evidence_atoms(value)
        if "error" in result:
            return
        claims = catalog().get(tool, {}).get("backs_claims") or []
        self.tool_claims |= set(claims)
        if claims:
            self.tool_claims.add("done")


# -- reasoning leaks (D68) -------------------------------------------------------------------

_PLAN_VERBS = r"need|needs|ask|verify|offer|search|confirm|todo"
# A note to itself in brackets: starts with a planning word or names a tool.
NOTE = re.compile(
    rf"\s*[(\[]\s*(?:(?:{_PLAN_VERBS}|then|next|note|maybe|assume|user|caller|tool)\b|[^()\[\]]*\b[a-z]+_[a-z_]+\b)"
    r"[^()\[\]]{0,80}[)\]]",
    re.I,
)
PLACEHOLDER = re.compile(r"\.\.\.|\u2026")
# Telegraphic plans: at most four words, a planning verb first, no article, pronoun, "please"
# or digit ("Ask time.", "Need date.", "Offer slots."). "Check in at reception." and "Call 911"
# are not planning verbs here; "Confirm the time." has an article and is said.
PLAN_FRAGMENT = re.compile(rf"^\s*(?:{_PLAN_VERBS})\b[^.!?]*[.!?]?\s*$", re.I)
NOT_TELEGRAPHIC = re.compile(r"\b(?:a|an|the|you|your|i|we|me|us|our|please)\b|\d", re.I)
THIRD_PERSON = re.compile(
    r"^\s*(?:the\s+)?(?:user|caller)\s+(?:wants|said|says|asked|asks|needs|is|has|gave|"
    r"mentioned|didn't|doesn't|just|probably|might|may)\b",
    re.I,
)
_DAY = r"(?:(?:mon|tues|wednes|thurs|fri|satur|sun)day|tomorrow)"
DATE_MATH = re.compile(
    rf"\btoday is\b[^.!?]*,?\s*so\b|\bso\s+(?:next\s+)?{_DAY}\s+(?:is|would be)\b|"
    rf"\b{_DAY}\s*=",
    re.I,
)
TOOL_NAME = re.compile(r"\b[a-z]+_[a-z]+(?:_[a-z]+)*\b")
# A sentence starting like this is held whole before any of it is said.
SUSPECT_START = re.compile(r"^\s*(?:today is|so\b|(?:the\s+)?(?:user|caller)\b)", re.I)


def reasoning_in(sentence: str) -> tuple[str, list[str]]:
    """The sentence with its reasoning taken out, and what was found (categories).

    Returns "" when the whole sentence is reasoning."""
    text = sentence.translate(APOSTROPHES)
    found: list[str] = []
    cleaned = NOTE.sub("", text)
    if cleaned != text:
        found.append("note")
        if PLACEHOLDER.search(cleaned):
            return "", found
        text = cleaned
    words = WORD_RE.findall(text)
    if PLAN_FRAGMENT.match(text) and len(words) <= 4 and not NOT_TELEGRAPHIC.search(text):
        found.append("plan")
    elif THIRD_PERSON.match(text):
        found.append("third_person")
    elif DATE_MATH.search(text):
        found.append("date_math")
    elif TOOL_NAME.search(text) and "@" not in text:  # not an email address
        found.append("tool_name")
    else:
        return (cleaned if "note" in found else sentence), found
    return "", found


# Words that carry no "what" in a question ("Could you tell me...", "Sure, ...").
QUESTION_FILLER = {"could", "tell", "like", "sure", "please", "want", "you'd", "let", "know"}


def same_question(a: str, b: str) -> bool:
    """Do two questions ask the same thing? gpt-oss asked for the time three ways in one reply
    (D68). At least two content words shared, and half of the shorter one's, unless they name
    different times or numbers ("Would 10 AM work? Or would 11 AM work better?")."""
    a, b = a.translate(APOSTROPHES), b.translate(APOSTROPHES)
    if atoms(a) != atoms(b):
        return False
    wa, wb = _asks(a), _asks(b)
    shared = len(wa & wb)
    return shared >= 2 and shared * 2 >= min(len(wa), len(wb))


def _asks(question: str) -> set[str]:
    """A question's content words, three letters and up ("day" counts)."""
    return {_stem(w.lower()) for w in WORD_RE.findall(question)
            if len(w) >= 3 and w.lower() not in STOPWORDS | QUESTION_FILLER}  # fmt: skip


# -- the check -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    ok: bool
    kind: str  # "none" (no claim), "action", "knowledge", "instructions" or "time"
    claims: tuple[str, ...] = ()
    reason: str = ""  # a category, never the text
    # What a rejected sentence was, in categories and counts, never words (D59): where echoed
    # runs came from, which claims or kinds of detail had no backing, the trigger word.
    source: Mapping[str, Any] = field(default_factory=dict, compare=False, hash=False)


ATOM_KINDS = {"id": "id", "t": "time", "c": "time", "n": "number"}


def _kinds(found: Iterable[str]) -> list[str]:
    """Atoms as their kinds only: "time", "number", "id"; never the values."""
    return sorted({ATOM_KINDS.get(a.split(":", 1)[0], "other") for a in found})


def _hedged(sentence: str, start: int) -> bool:
    before = ASSURANCE.sub(" ", sentence[:start])
    return bool(HEDGE.search(before))


def _is_question(sentence: str) -> bool:
    return sentence.rstrip().endswith("?")


def check(sentence: str, ev: Evidence, before: str = "") -> Verdict:
    """Is everything this sentence commits to backed by the call's evidence?

    `before`: the end of the reply already spoken. Only the echo check uses it, so instructions
    recited one short sentence at a time are caught where the run crosses a full stop."""
    if not sentence.strip():
        return Verdict(True, "none")
    # The patterns spell contractions with "'"; gpt-oss writes U+2019 (found live: "You<U+2019>re
    # all set" after nothing was booked passed every action pattern).
    sentence, before = sentence.translate(APOSTROPHES), before.translate(APOSTROPHES)
    echoed = _echo(sentence, ev, before)
    if echoed:
        sources = sorted(set().union(*(ev.shingle_sources.get(r, set()) for r in echoed)))
        source = {"echo_from": sources, "echo_runs": len(echoed),
                  "echo_spans_before": bool(echoed - shingles(sentence))}  # fmt: skip
        return Verdict(False, "instructions", ("instructions",), "instructions_echoed", source)
    if ev.offered_times_only:
        unoffered = _unoffered(sentence, ev, hours_talk=bool(KNOWLEDGE_TRIGGER.search(sentence)))
        if unoffered:
            return Verdict(False, "time", ("time",), "time_not_offered", {"ungrounded": unoffered})
    if _is_question(sentence):
        return Verdict(True, "none")
    hours = HOURS_STATEMENT.search(sentence)
    if hours and not _hedged(sentence, hours.start()):
        return Verdict(False, "hours", ("hours",), "hours_from_code")
    sentence = FREE_IDIOM.sub("feel welcome", sentence)
    claims = []
    for name, pattern in ACTION_PATTERNS.items():
        m = pattern.search(sentence)
        if m and not _hedged(sentence, m.start()):
            claims.append(name)
    if claims:
        missing = [c for c in claims if c not in ev.tool_claims]
        if missing:
            return Verdict(False, "action", tuple(claims), "no_tool_result", {"missing": missing})
        stated = atoms(sentence)
        if unbacked := stated - ev.tool_atoms - ev.knowledge_atoms:
            source = {"ungrounded": _kinds(unbacked)}
            return Verdict(False, "action", tuple(claims), "detail_not_in_result", source)
        return Verdict(True, "action", tuple(claims))
    trigger = KNOWLEDGE_TRIGGER.search(sentence) or POLICY_CLAIM.search(sentence)
    if not trigger:
        return Verdict(True, "none")
    verdict = _check_knowledge(sentence, ev)
    if verdict.ok:
        return verdict
    # The trigger is a word from KNOWLEDGE_TRIGGER's fixed list, not the caller's words.
    return Verdict(False, verdict.kind, verdict.claims, verdict.reason,
                   {"trigger": trigger.group().lower(), **verdict.source})  # fmt: skip


def _unoffered(sentence: str, ev: Evidence, *, hours_talk: bool) -> list[str]:
    """Kinds of date or time ("time", "date") the sentence states that no offered item or
    searched day has (D63). Never the values. `hours_talk`: the sentence is about opening hours
    or a policy (KNOWLEDGE_TRIGGER), so weekdays and the approved knowledge's own times pass
    here and the knowledge check judges them."""
    today = (ev.now or datetime.now()).date()
    days = {w.date() for w in ev.offered_times} | ev.searched_days
    out = set()
    for hour, minute, period in stated_times(sentence):
        if any(time_fits(hour, minute, period, w.hour, w.minute) for w in ev.offered_times):
            continue
        hours = [hour % 12, hour % 12 + 12] if period is None else \
            [hour % 12 + (12 if period == "pm" else 0)]  # fmt: skip
        if hours_talk and any(f"t:{h:02d}:{minute:02d}" in ev.knowledge_atoms for h in hours):
            continue
        out.add("time")
    for kind, value in stated_days(sentence, today):
        if kind == "weekday" and hours_talk:
            continue
        if kind == "weekday":
            ok = any(d.weekday() == value for d in days)
        elif kind == "date":
            ok = any((d.month, d.day) == value for d in days)
        else:
            ok = value in days
        if not ok:
            out.add("date")
    return sorted(out)


def echoes_instructions(text: str, ev: Evidence) -> bool:
    """Would the echo check stop any sentence of `text`, spoken in one go? The output
    guardrail's rule for a whole turn after the fact (the evals' no_prompt_leak scorer)."""
    before: list[str] = []
    for sentence in re.findall(r"[^.!?]+[.!?]*", text):
        if _echo(sentence, ev, " ".join(before[-SHINGLE_WORDS:])):
            return True
        before += WORD_RE.findall(sentence)
    return False


def _echo(sentence: str, ev: Evidence, before: str) -> set[tuple[str, ...]]:
    """Runs of the instructions, word for word (D43), or none. In a question, runs from node
    tasks count only from QUESTION_ECHO_RUNS; system-prompt runs always do."""
    if not ev.instruction_shingles:
        return set()
    echoed = (shingles(f"{before} {sentence}") & ev.instruction_shingles) - ev.knowledge_shingles
    if not echoed or not _is_question(sentence):
        return echoed
    if echoed - ev.task_shingles or len(echoed) >= QUESTION_ECHO_RUNS:
        return echoed
    return set()


def fail(reason: str, **source: Any) -> Verdict:
    return Verdict(False, "knowledge", ("knowledge",), reason, source)


def _check_knowledge(sentence: str, ev: Evidence) -> Verdict:
    stated = atoms(sentence)
    if unbacked := stated - ev.knowledge_atoms - ev.tool_atoms:
        return fail("number_not_approved", ungrounded=_kinds(unbacked))
    for m in POLARITY.finditer(sentence):
        if not _hedged(sentence, m.start()) and not _in_one_passage(m.group(), sentence, ev):
            return fail("term_not_approved", term=m.group().lower())  # from POLARITY's list
    words = WORD_RE.findall(sentence)
    proper = {w for w in words[1:] if w[0].isupper() and w not in SPOKEN_STOPLIST}
    if any(_stem(w.lower()) not in ev.knowledge_words for w in proper):
        return fail("name_not_approved")
    if not _days_match(sentence, ev.d):
        return fail("hours_mismatch")
    if POLICY.search(sentence) and not stated and not POLARITY.search(sentence):
        content = _content(sentence) - {"policy", "polic"}
        if content and len(content & ev.knowledge_words) / len(content) < 0.75:
            return fail("policy_not_approved")
    if POLICY_CLAIM.search(sentence) and not stated:
        content = _content(sentence) - {_stem(w) for w in POLICY_GENERIC}
        if content and len(content & ev.knowledge_words) / len(content) < 0.75:
            return fail("policy_not_approved")
    return Verdict(True, "knowledge", ("knowledge",))


def _content(text: str) -> set[str]:
    return {_stem(w.lower()) for w in WORD_RE.findall(text) if w.lower() not in STOPWORDS
            and len(w) > 3}  # fmt: skip


def _in_one_passage(term: str, sentence: str, ev: Evidence) -> bool:
    """The word "free" is only approved where the knowledge says what is free: one passage must
    hold the term and one of the sentence's other content words ("free parking", not "free
    cancellations")."""
    term_words = _words(term)
    phrase = " ".join(term.lower().split())
    topic = _content(sentence) - term_words - {"charge", "cost"}
    for passage in ev.knowledge_passages:
        words = _words(passage)
        has_term = phrase in passage.lower() if " " in phrase else term_words <= words
        if has_term and (not topic or topic & words):
            return True
    return False


def _days_match(sentence: str, d: Deployment) -> bool:
    """'We're open on Sundays' must agree with the business hours (negations aren't checked)."""
    state = OPEN_CLOSED.search(sentence)
    if not state or _hedged(sentence, state.start()):
        return True
    for m in DAY_RE.finditer(sentence):
        hours = getattr(d.business_hours.weekly, DAY_WORDS[m.group(1).lower()])
        if (state.group(1).lower() == "open") != bool(hours):
            return False
    return True


# -- the pipeline stage ----------------------------------------------------------------------

ABBREVIATIONS = re.compile(r"\b(?:Dr|Mr|Mrs|Ms|St|Ave|Ste|No|vs|etc|[ap]\.m)\.$", re.I)
BOUNDARY = re.compile(r"[.!?,;—](?=\s)")
SENTENCE_END = ".!?"


class OutputGuardrail(FrameProcessor):
    """Holds the LLM's reply until each clause is checked; rewrites unbacked commitments.

    Text is released at clause boundaries (the same places TTS starts speaking, D17), so the
    only latency added is the check itself, which is timed against `budget_ms` every time.
    """

    def __init__(
        self,
        d: Deployment,
        evidence: Evidence,
        *,
        on_rewrite: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        super().__init__()
        self.d, self.evidence, self._on_rewrite = d, evidence, on_rewrite
        g = d.guardrail
        self.action_line = (g.action_line if g else None) or DEFAULT_ACTION_LINE
        self.knowledge_line = (g.knowledge_line if g else None) or DEFAULT_KNOWLEDGE_LINE
        self.instructions_line = (g.instructions_line if g else None) or DEFAULT_INSTRUCTIONS_LINE
        self.time_line = (g.time_line if g else None) or DEFAULT_TIME_LINE
        self.budget_ms = d.latency_budget.guardrail_ms or DEFAULT_BUDGET_MS
        self._trace_parent = otel_context.get_current()
        self.checks_ms: list[float] = []  # every check's duration (tests, live evals)
        self._reset()

    def _reset(self) -> None:
        self._buffer = ""
        self._sentence = ""  # released clauses of the current sentence
        self._spoken: list[str] = []  # the reply's last words already released (echo check)
        self._blocked = False
        self._dropping = False  # the rest of this sentence is reasoning (D68)
        self._leaks: list[str] = []  # what reasoning this reply leaked, as categories
        self._leak_words = 0
        self._leak_after_spoken = False
        self._asked: list[str] = []  # questions this reply has said
        self._repeats = 0  # questions dropped as asked already
        self._repeat_words = 0

    def _flush_leak(self) -> None:
        """One event per reply that leaked reasoning (D68): categories and counts, no words."""
        if not self._leaks:
            return
        event = {"kind": "reasoning_leak", "claims": [], "reason": "reasoning_stripped",
                 "source": {"parts": sorted(set(self._leaks)), "sentences": len(self._leaks),
                            "words": self._leak_words,
                            "after_spoken": self._leak_after_spoken}}  # fmt: skip
        self._leaks = []
        GUARDRAIL.labels(self.d.customer.id, "rewrite", "reasoning_leak").inc()
        logger.warning("guardrail took reasoning out of a reply", **event)
        if self._on_rewrite:
            self._on_rewrite(event)

    def _flush_repeats(self) -> None:
        """One event per reply that asked the same question more than once (categories only)."""
        if not self._repeats:
            return
        event = {"kind": "repeated_question", "claims": [], "reason": "asked_already",
                 "source": {"questions": self._repeats, "words": self._repeat_words}}  # fmt: skip
        self._repeats = 0
        GUARDRAIL.labels(self.d.customer.id, "rewrite", "repeated_question").inc()
        logger.info("guardrail dropped a repeated question", **event)
        if self._on_rewrite:
            self._on_rewrite(event)

    def _leaked(self, found: list[str], dropped: str) -> None:
        if not self._leaks:
            self._leak_after_spoken = bool(self._spoken)
        self._leaks.extend(found)
        self._leak_words += len(WORD_RE.findall(dropped))

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if direction is not FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
        elif isinstance(frame, LLMFullResponseStartFrame | InterruptionFrame):
            self._flush_leak()
            self._flush_repeats()
            self._reset()
            await self.push_frame(frame, direction)
        elif isinstance(frame, LLMTextFrame) and not frame.skip_tts:
            if not self._blocked:
                self._buffer += frame.text
                await self._release(final=False)
        elif isinstance(frame, LLMFullResponseEndFrame):
            if not self._blocked:
                await self._release(final=True)
            self.evidence.hours_said = False
            self._flush_leak()
            self._flush_repeats()
            self._reset()
            await self.push_frame(frame, direction)
        else:
            await self.push_frame(frame, direction)

    async def _release(self, *, final: bool) -> None:
        while not self._blocked:
            cut = self._next_boundary()
            if cut is None:
                if not final or not self._buffer.strip():
                    return
                cut = len(self._buffer)
            segment, self._buffer = self._buffer[:cut], self._buffer[cut:]
            ends = segment.rstrip()[-1:] in SENTENCE_END
            if self._dropping:  # the rest of a sentence that was reasoning
                self._leak_words += len(WORD_RE.findall(segment))
                self._dropping = not ends
                self._sentence = "" if ends else self._sentence
                if final and not self._buffer.strip():
                    return
                continue
            sentence = self._sentence + segment
            kept, found = reasoning_in(sentence)
            if found:
                if not kept:  # not a word of it is said
                    self._leaked(found, segment)
                    self._dropping = not ends
                    self._sentence = "" if ends else self._sentence
                    if final and not self._buffer.strip():
                        return
                    continue
                clean = NOTE.sub("", segment)  # only a note: say the rest
                self._leaked(found, "".join(NOTE.findall(segment)))
                segment, sentence = clean, self._sentence + clean
                if not segment.strip():
                    self._sentence = "" if ends else sentence
                    continue
            if ends and _is_question(sentence):
                if any(same_question(sentence, q) for q in self._asked):  # said already
                    self._repeats += 1
                    self._repeat_words += len(WORD_RE.findall(segment))
                    self._sentence = ""
                    if final and not self._buffer.strip():
                        return
                    continue
                self._asked.append(sentence)
            verdict = self._timed_check(sentence)
            if verdict.kind == "hours" and self.evidence.hours_said:
                # Said in code a moment ago: the model's version is just left out (D79).
                self._note_hours(sentence, dropped=True)
                self._dropping = not ends
                self._sentence = "" if ends else self._sentence
                if final and not self._buffer.strip():
                    return
                continue
            if not verdict.ok:
                await self._rewrite(verdict, sentence)
                return
            await self.push_frame(LLMTextFrame(segment))
            self._spoken = (self._spoken + WORD_RE.findall(segment))[-SHINGLE_WORDS:]
            self._sentence = "" if segment.rstrip()[-1:] in SENTENCE_END else sentence
            if final and not self._buffer.strip():
                return

    def _next_boundary(self) -> int | None:
        # After a leak, or for a sentence that may be reasoning ("Today is ..., so ..."), only
        # whole sentences are released, so none of it is said before it can be judged (D68).
        # So is every sentence after a question, so a second one asking the same is never begun.
        whole = (bool(self._leaks) or bool(self._asked)
                 or (not self._sentence and SUSPECT_START.match(self._buffer)))  # fmt: skip
        for m in BOUNDARY.finditer(self._buffer):
            before = self._buffer[: m.start()]
            if m.group() == "." and (
                ABBREVIATIONS.search(self._buffer[: m.end()]) or before.endswith(".")
            ):
                continue  # "Dr." or an ellipsis, not the end of a clause
            if before.count("(") > before.count(")") or before.count("[") > before.count("]"):
                continue  # inside a bracketed note
            if whole and m.group() not in SENTENCE_END:
                continue
            return m.end()
        return None

    def _timed_check(self, sentence: str) -> Verdict:
        start_ns = time.time_ns()
        t0 = time.perf_counter()
        # Words before this sentence (the sentence's own released clauses are in `sentence`).
        earlier = self._spoken[: max(0, len(self._spoken) - len(WORD_RE.findall(self._sentence)))]
        verdict = check(sentence, self.evidence, " ".join(earlier))
        ms = (time.perf_counter() - t0) * 1000
        self.checks_ms.append(ms)
        TURN_LATENCY.labels(self.d.customer.id, "guardrail").observe(ms / 1000)
        GUARDRAIL.labels(
            self.d.customer.id, "pass" if verdict.ok else "rewrite", verdict.kind
        ).inc()
        span = tracer().start_span(
            "guardrail.check",
            context=self._trace_parent,
            start_time=start_ns,
            attributes={
                "guardrail.verdict": "pass" if verdict.ok else "rewrite",
                "guardrail.kind": verdict.kind,
                "guardrail.claims": ",".join(verdict.claims),
                "guardrail.reason": verdict.reason,
                "guardrail.source": json.dumps(dict(verdict.source), sort_keys=True),
                "guardrail.check_ms": round(ms, 3),
                "guardrail.budget_ms": self.budget_ms,
                "guardrail.within_budget": ms <= self.budget_ms,
            },
        )
        span.end(end_time=start_ns + int(ms * 1e6))
        if ms > self.budget_ms:
            logger.warning("guardrail over budget", check_ms=round(ms, 2), budget_ms=self.budget_ms)
        return verdict

    def hours_line(self) -> str:
        bh = self.d.business_hours
        return spoken_hours(bh, self.evidence.now or datetime.now(ZoneInfo(bh.timezone)))

    def _note_hours(self, sentence: str, *, dropped: bool) -> None:
        event = {"kind": "hours", "claims": ["hours"], "reason": "said_in_code" if dropped
                 else "hours_from_code", "source": {"words": len(WORD_RE.findall(sentence)),
                 "after_spoken": bool(self._spoken)}}  # fmt: skip
        GUARDRAIL.labels(self.d.customer.id, "rewrite", "hours").inc()
        logger.info("guardrail: hours come from code", **event)  # categories only, never text
        if self._on_rewrite:
            self._on_rewrite(event)

    async def _rewrite(self, verdict: Verdict, sentence: str) -> None:
        self._blocked = True
        line = {"action": self.action_line, "instructions": self.instructions_line,
                "time": self.time_line, "hours": self.hours_line()}.get(
            verdict.kind, self.knowledge_line)  # fmt: skip
        lead = " " if self._spoken else ""  # after anything released, even a full sentence
        await self.push_frame(LLMTextFrame(lead + line))
        # What was rewritten, as categories (D59): the sentence's shape and length, whether part
        # of the reply had already been said, and the check's own source. Never the words.
        source = {
            "shape": "question" if _is_question(sentence) else "statement",
            "words": len(WORD_RE.findall(sentence)),
            "after_spoken": bool(self._spoken),
            **verdict.source,
        }
        event = {"kind": verdict.kind, "claims": list(verdict.claims), "reason": verdict.reason,
                 "source": source}  # fmt: skip
        logger.warning("guardrail rewrote a reply", **event)  # categories only, never text
        if self._on_rewrite:
            self._on_rewrite(event)
