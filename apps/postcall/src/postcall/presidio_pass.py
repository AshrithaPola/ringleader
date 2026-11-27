"""Second redaction pass, post-call, with Microsoft Presidio (D21, D28).

Runs on transcript text the rule-based pass (voice_runtime.redaction, D18) already redacted at
insert time, and catches what rules can't:
- names with no cue ("Jordan Testwell here, quick question"), via spaCy NER (PERSON);
- dates read as bare digits ("oh three oh five ninety", "03051990"), via a custom recognizer
  that needs birth context nearby;
- record, member and employee ids the rules didn't label, via custom recognizers;
- a short list of medications and symptoms (PHI, though not identifiers).

Output uses the same typed placeholders as the rule pass ([NAME], [DOB], ...). Appointment
times are kept on purpose: Presidio's generic DATE_TIME is not used (D18 keeps them too).
The business's own public names (staff, FAQ facts) are allow-listed, as in the rule pass.
"""

import re
from dataclasses import dataclass, field
from functools import cache

from presidio_analyzer import (
    AnalyzerEngine,
    Pattern,
    PatternRecognizer,
    RecognizerResult,
)
from presidio_analyzer.nlp_engine import NlpEngineProvider

from voice_runtime.config import Deployment
from voice_runtime.redaction import redactor_for

MODEL = "en_core_web_sm"  # 3.8.0, pinned in apps/postcall/pyproject.toml
VERSION = "presidio-2.2.366+en_core_web_sm-3.8.0"
THRESHOLD = 0.5

_DIGIT = r"(?:oh|o|zero|one|two|three|four|five|six|seven|eight|nine)"
_TENS = r"(?:ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen"
_TENS += r"|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)"
_WORD = rf"(?:{_DIGIT}|{_TENS})"
BIRTH_CONTEXT = ["born", "birth", "birthday", "dob", "date of birth"]

MEDICAL_TERMS = [
    # Common medications and symptoms. A starting list, not a vocabulary: see D28 limits.
    "metformin", "lisinopril", "atorvastatin", "amlodipine", "insulin", "levothyroxine",
    "albuterol", "ibuprofen", "amoxicillin", "prednisone", "sertraline", "warfarin",
    "chest pain", "shortness of breath", "migraine", "fever", "rash", "dizziness", "nausea",
    "anxiety", "depression", "diabetes", "asthma", "high blood pressure", "pregnant",
]  # fmt: skip

# Presidio entity -> (deployment pii entity that enables it, placeholder)
ENTITIES = {
    "PERSON": ("person_name", "[NAME]"),
    "BARE_DIGIT_DATE": ("date_of_birth", "[DOB]"),
    "PHONE_NUMBER": ("phone_number", "[PHONE]"),
    "EMAIL_ADDRESS": ("email", "[EMAIL]"),
    "RECORD_ID": ("medical_record_number", "[MRN]"),
    "MEMBER_ID": ("insurance_id", "[INSURANCE_ID]"),
    "EMPLOYEE_ID": ("employee_id", "[EMPLOYEE_ID]"),
    "US_SSN": ("ssn", "[SSN]"),
    "CREDIT_CARD": ("credit_card", "[CARD]"),
    "MEDICAL_TERM": (None, "[MEDICAL]"),  # always on where the deployment redacts at all
}


def custom_recognizers() -> list[PatternRecognizer]:
    return [
        PatternRecognizer(
            supported_entity="BARE_DIGIT_DATE",
            name="bare_digit_date",
            patterns=[
                # "oh three oh five ninety", "three five nineteen ninety"
                Pattern("spoken digits", rf"\b{_WORD}(?:[\s,-]+{_WORD}){{2,6}}\b", 0.2),
                # 03051990, 3/5/1990 without separators handled by the rule pass
                Pattern(
                    "packed digits",
                    r"\b(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])(?:19|20)?[0-9]{2}\b",
                    0.2,
                ),
            ],
            context=BIRTH_CONTEXT,  # without birth context the score stays below THRESHOLD
        ),
        PatternRecognizer(
            supported_entity="RECORD_ID",
            name="record_id",
            patterns=[Pattern("record id", r"\b[A-Z]{2,5}-?[0-9]{4,10}\b", 0.35)],
            context=["mrn", "medical record", "record number", "chart", "patient id"],
        ),
        PatternRecognizer(
            supported_entity="MEMBER_ID",
            name="member_id",
            patterns=[Pattern("member id", r"\b(?=[A-Z0-9]*[0-9])[A-Z0-9]{6,15}\b", 0.2)],
            context=["member", "subscriber", "policy", "insurance", "group number"],
        ),
        PatternRecognizer(
            supported_entity="EMPLOYEE_ID",
            name="employee_id",
            patterns=[Pattern("employee id", r"\b[Ee][0-9]{4,8}\b", 0.45)],
            context=["employee", "badge", "staff id", "employee number"],
        ),
        PatternRecognizer(
            supported_entity="MEDICAL_TERM",
            name="medical_terms",
            deny_list=MEDICAL_TERMS,
            deny_list_score=0.6,
        ),
    ]


@cache
def analyzer() -> AnalyzerEngine:
    """Loaded once per process (~1 s): the spaCy model and the recognizers."""
    nlp = NlpEngineProvider(
        nlp_configuration={
            "nlp_engine_name": "spacy",
            "models": [{"lang_code": "en", "model_name": MODEL}],
        }
    ).create_engine()
    engine = AnalyzerEngine(nlp_engine=nlp, supported_languages=["en"])
    for recognizer in custom_recognizers():
        engine.registry.add_recognizer(recognizer)
    return engine


@dataclass
class Result:
    text: str
    found: dict[str, int] = field(default_factory=dict)  # placeholder -> count


class PresidioPass:
    """Per deployment: which entities to look for, and which public names to leave alone."""

    def __init__(self, d: Deployment) -> None:
        enabled = set(d.pii_redaction.entities) if d.pii_redaction.enabled else set()
        self.enabled = enabled
        self.entities = [
            e for e, (pii, _) in ENTITIES.items() if enabled and (pii is None or pii in enabled)
        ]
        rules = redactor_for(d)
        # Public names the rule pass keeps (staff, the business, FAQ words, the persona): same
        # here, compared without case (Presidio's own allow list is case-sensitive).
        self.public = {w.lower() for w in rules._public_names if len(w) > 2}

    def redact(self, text: str) -> Result:
        if not self.entities or not text.strip():
            return Result(text)
        results = analyzer().analyze(
            text=text, language="en", entities=self.entities, score_threshold=THRESHOLD
        )
        kept = [
            r
            for r in results
            if not self._inside_placeholder(text, r) and not self._public(text[r.start : r.end])
        ]
        return self._apply(text, kept)

    def _public(self, span: str) -> bool:
        words = re.findall(r"[a-z][a-z'-]+", span.lower())
        return bool(words) and all(w in self.public for w in words)

    @staticmethod
    def _inside_placeholder(text: str, r: RecognizerResult) -> bool:
        """Already redacted by the rule pass, e.g. the NAME in [NAME]."""
        return (
            text[max(0, r.start - 1) : r.start] == "["
            or re.fullmatch(r"\[?[A-Z_]+\]?", text[r.start : r.end]) is not None
        )

    def _apply(self, text: str, results: list[RecognizerResult]) -> Result:
        # Longest, then highest-scoring span wins where spans overlap.
        chosen: list[RecognizerResult] = []
        for r in sorted(results, key=lambda r: (-(r.end - r.start), -r.score)):
            if all(r.end <= c.start or r.start >= c.end for c in chosen):
                chosen.append(r)
        found: dict[str, int] = {}
        out, pos = [], 0
        for r in sorted(chosen, key=lambda r: r.start):
            placeholder = ENTITIES[r.entity_type][1]
            out.append(text[pos : r.start])
            out.append(placeholder)
            found[placeholder] = found.get(placeholder, 0) + 1
            pos = r.end
        out.append(text[pos:])
        return Result("".join(out), found)
