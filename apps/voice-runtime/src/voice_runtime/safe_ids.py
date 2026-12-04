"""Identifiers a business issues that aren't about a person, kept by both redaction passes (D48).

A helpdesk ticket number (INC-004211) or an appointment confirmation code has letters and
digits, so the rule pass (D18) would remove it as a record id and Presidio (D28) as a member
id. The caller needs it read back and staff need it in the transcript, and it identifies a
ticket, not a patient. Each deployment lists its own formats in
`pii_redaction.safe_id_patterns`. Both passes never redact a safe match: a detection inside
one is dropped, and a detection that runs over one ("Ticket INC-004211" tagged as a name) is
cut down to the parts outside it, which are still redacted.

A pattern is checked when the deployment loads: it must match each of its examples in full
and none of PROBES. That stops a pattern like `[0-9]+` or `\\S+` from quietly keeping phone
numbers.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Protocol

# Caller data a safe pattern must never match in full. Written and spoken-STT forms.
PROBES = (
    "202-555-0143",
    "2025550143",
    "(202) 555-0143",
    "+1 202 555 0143",
    "555-0143",
    "123-45-6789",
    "123456789",
    "4111111111111111",
    "4111 1111 1111 1111",
    "jordan.testwell@example.com",
    "03/05/1990",
    "1990-03-05",
    "03051990",
    "1234",
    "12345",
    "1234567",
    "Jordan",
    "Jordan Testwell",
    "123 Main Street",
)


class _Spec(Protocol):
    @property
    def name(self) -> str: ...
    @property
    def pattern(self) -> str: ...
    @property
    def examples(self) -> Sequence[str]: ...


def _compile(pattern: str) -> re.Pattern[str]:
    # Whole words only: "INC-004211" in "INC-0042119" or "XINC-004211" is not a match.
    return re.compile(rf"(?<![\w-])(?:{pattern})(?![\w-])", re.I)


def problems(specs: Iterable[_Spec], where: str = "pii_redaction.safe_id_patterns") -> list[str]:
    out = []
    for i, spec in enumerate(specs):
        at = f"{where}.{i} ({spec.name})"
        try:
            whole = re.compile(spec.pattern, re.I)
        except re.error as e:
            out.append(f"{at}: not a valid regular expression: {e}")
            continue
        missed = [x for x in spec.examples if not whole.fullmatch(x)]
        if missed:
            out.append(f"{at}: does not match its examples: {', '.join(missed)}")
        caught = [p for p in PROBES if whole.fullmatch(p)]
        if caught:
            out.append(
                f"{at}: too broad, it would keep caller data such as {', '.join(caught[:3])}"
            )
    return out


@dataclass(frozen=True)
class SafeIds:
    patterns: tuple[re.Pattern[str], ...] = ()

    @classmethod
    def of(cls, specs: Iterable[_Spec] | None) -> "SafeIds":
        return cls(tuple(_compile(s.pattern) for s in specs or ()))

    def spans(self, text: str) -> list[tuple[int, int]]:
        return [(m.start(), m.end()) for p in self.patterns for m in p.finditer(text)]

    @staticmethod
    def outside(
        text: str, spans: Sequence[tuple[int, int]], start: int, end: int
    ) -> list[tuple[int, int]]:
        """The parts of [start, end) outside every safe match. Where a safe match cut a piece,
        spaces and punctuation at the cut are trimmed; a piece with no letter or digit left is
        dropped. The detection's own edges are left as they were."""
        # (start, end, start was cut, end was cut)
        pieces = [(start, end, False, False)]
        for s, e in sorted(spans):
            nxt = []
            for a, b, cut_a, cut_b in pieces:
                if e <= a or b <= s:
                    nxt.append((a, b, cut_a, cut_b))
                    continue
                if a < s:
                    nxt.append((a, s, cut_a, True))
                if e < b:
                    nxt.append((e, b, True, cut_b))
            pieces = nxt
        out = []
        for a, b, cut_a, cut_b in pieces:
            while cut_a and a < b and not text[a].isalnum():
                a += 1
            while cut_b and b > a and not text[b - 1].isalnum():
                b -= 1
            if any(ch.isalnum() for ch in text[a:b]):
                out.append((a, b))
        return out
