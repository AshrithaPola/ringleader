"""The safe id matcher shared by both redaction passes (D48)."""

from voice_runtime.config.models import SafeIdPattern
from voice_runtime.safe_ids import PROBES, SafeIds, problems

TICKET = SafeIdPattern(name="ticket", pattern="INC[- ]?[0-9]{4,6}", examples=["INC-004211"])


def test_whole_words_only() -> None:
    ids = SafeIds.of([TICKET])
    assert ids.spans("see INC-004211.") == [(4, 14)]
    assert ids.spans("INC-0042119 XINC-004211 INC-004211x") == []


def test_outside_cuts_a_detection_around_a_safe_match() -> None:
    text = "Jordan INC-004211 called"
    safe = SafeIds.of([TICKET]).spans(text)
    assert SafeIds.outside(text, safe, 0, 17) == [(0, 6)]  # "Jordan"
    assert SafeIds.outside(text, safe, 7, 17) == []  # the id itself
    assert SafeIds.outside(text, safe, 0, 24) == [(0, 6), (18, 24)]  # both sides
    assert SafeIds.outside(text, safe, 18, 24) == [(18, 24)]  # no overlap: unchanged


def test_outside_keeps_the_detections_own_edges() -> None:
    text = "(202) 555-0143"
    assert SafeIds.outside(text, [], 0, len(text)) == [(0, len(text))]


def test_a_pattern_that_keeps_caller_data_is_refused() -> None:
    for broad in (r"\S+", r"[0-9-]+", r"[a-z ]+", r"[A-Z0-9.@]+"):
        spec = SafeIdPattern(name="x", pattern=broad, examples=["AB"] if "a-z" in broad else ["1"])
        assert any("too broad" in p for p in problems([spec])), broad


def test_the_demo_patterns_pass_and_match_no_probe() -> None:
    assert problems([TICKET]) == []
    assert SafeIds.of([TICKET]).spans(" ".join(PROBES)) == []
