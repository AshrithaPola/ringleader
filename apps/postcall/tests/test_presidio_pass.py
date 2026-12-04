"""The post-call Presidio pass (D28): what it catches after the rule pass, and what it doesn't."""

import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
from spacy.util import is_package

from postcall import presidio_pass
from postcall.presidio_pass import PresidioPass, model_name
from postcall.run import run
from voice_runtime.config import load_deployment
from voice_runtime.redaction import redactor_for

ROOT = Path(__file__).parents[3]
CLINIC = load_deployment(ROOT / "deployments/clinic-demo/deployment.yaml")
HELPDESK = load_deployment(ROOT / "deployments/it-helpdesk-demo/deployment.yaml")


def both(text: str, d=CLINIC) -> tuple[str, str]:  # type: ignore[no-untyped-def]
    """(after the rule pass, after both passes), the order production runs them in."""
    rules = redactor_for(d).redact(text)[0]
    return rules, PresidioPass(d).redact(rules).text


# -- what the rule pass misses and Presidio catches ----------------------------------------------


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("Jordan Testwell here, quick question.", "[NAME] here, quick question."),
        ("Priya Sampleton wants to reschedule.", "[NAME] wants to reschedule."),
    ],
)
def test_names_with_no_cue(said: str, expected: str) -> None:
    rules, final = both(said)
    assert rules == said  # D18's documented limit
    assert final == expected


@pytest.mark.parametrize(
    "said",
    ["My date of birth is oh three oh five ninety.", "My birthday is three five ninety."],
)
def test_bare_digit_dates_near_birth_words(said: str) -> None:
    rules, final = both(said)
    assert rules == said  # D18: "dates spoken as bare digits" are not covered
    assert "[DOB]" in final and "ninety" not in final


def test_medications_and_symptoms() -> None:
    rules, final = both("I take metformin and have chest pain sometimes.")
    assert rules == "I take metformin and have chest pain sometimes."
    assert final == "I take [MEDICAL] and have [MEDICAL] sometimes."


def test_uncued_employee_id_for_the_helpdesk() -> None:
    p = PresidioPass(HELPDESK)
    assert p.redact("Employee E10234 calling.").text == "Employee [EMPLOYEE_ID] calling."


# -- the business's own ids, kept by both passes (D48) ---------------------------------------


@pytest.mark.parametrize(
    "said",
    ["My ticket number is INC-004211.", "it's inc 4211, still open", "Ticket INC4211 please."],
)
def test_helpdesk_ticket_numbers_survive_both_passes(said: str) -> None:
    assert both(said, HELPDESK) == (said, said)


def test_helpdesk_ticket_kept_while_the_caller_is_removed() -> None:
    _, final = both("Jordan Testwell here about INC-004211, employee E10234.", HELPDESK)
    assert final == "[NAME] here about INC-004211, employee [EMPLOYEE_ID]."


@pytest.mark.parametrize("said", ["My confirmation code is MG-4K7Q2P.", "code mg-83k2qa, yes"])
def test_clinic_confirmation_codes_survive_both_passes(said: str) -> None:
    assert both(said) == (said, said)


def test_presidio_keeps_safe_ids_the_rule_pass_never_saw() -> None:
    # Presidio on its own (as if the rule pass had been off) still keeps them.
    p = PresidioPass(HELPDESK)
    text = p.redact("Ticket INC-004211, chart number INC-004212.").text
    assert "INC-004211" in text and "chart number INC-004212." in text
    assert PresidioPass(CLINIC).redact("My member ID is MG-4K7Q2P").text == (
        "My member ID is MG-4K7Q2P"
    )


def test_a_detection_running_over_a_safe_id_keeps_the_id_and_redacts_the_rest() -> None:
    p = PresidioPass(HELPDESK)
    from presidio_analyzer import RecognizerResult

    text = "Jordan INC-004211 called"
    cut = p._outside_safe_ids(text, [RecognizerResult("PERSON", 0, 17, 0.9)])
    assert [(r.start, r.end) for r in cut] == [(0, 6)]
    assert p._apply(text, cut).text == "[NAME] INC-004211 called"


def test_presidio_still_redacts_ids_that_are_not_safe() -> None:
    assert PresidioPass(CLINIC).redact("My member ID is INC004211").text == (
        "My member ID is [INSURANCE_ID]"
    )


def test_counts_what_it_added() -> None:
    result = PresidioPass(CLINIC).redact("Jordan Testwell takes metformin.")
    assert result.found == {"[NAME]": 1, "[MEDICAL]": 1}


# -- what it leaves alone -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "said",
    [
        "Can I come at two thirty on Tuesday?",  # appointment times (no DATE_TIME, D18)
        "Thanks for calling Maple Grove Family Clinic, this is Ava.",  # the business, the persona
        "I see Dr. Okafor on Wednesdays.",  # staff (public)
        "Is there parking behind the building?",
        "Three five ninety",  # digits without birth context
    ],
)
def test_no_false_positives(said: str) -> None:
    assert PresidioPass(CLINIC).redact(said).text == said


def test_never_touches_what_the_rule_pass_redacted() -> None:
    text = "[NAME], born [DOB], called from [PHONE]."
    assert PresidioPass(CLINIC).redact(text).text == text


def test_only_what_the_deployment_lists() -> None:
    names_only = CLINIC.model_copy(
        update={
            "pii_redaction": CLINIC.pii_redaction.model_copy(update={"entities": ["person_name"]})
        }
    )
    assert PresidioPass(names_only).redact(
        "Jordan Testwell, born oh three oh five ninety"
    ).text == ("[NAME], born oh three oh five ninety")
    off = CLINIC.model_copy(
        update={"pii_redaction": CLINIC.pii_redaction.model_copy(update={"enabled": False})}
    )
    assert PresidioPass(off).redact("Jordan Testwell").text == "Jordan Testwell"


# -- limits (D28): each documented, each pinned by a test ----------------------------------------


LONE_NAMES = [
    "Ashritha here, quick question.",
    "Hi, Ashritha here.",
    "This is Ashritha.",
    "Ashritha calling about my appointment.",
]


def test_limit_the_small_model_misses_a_lone_uncommon_name() -> None:
    # Why production uses the large model (D32): the small one (CI's) doesn't know every name.
    said = "Ashritha here, quick question."
    assert PresidioPass(CLINIC, model="en_core_web_sm").redact(said).text == said


@pytest.mark.skipif(
    not is_package("en_core_web_lg"),
    reason="production's model isn't installed: make postcall-test-large (D32)",
)
@pytest.mark.parametrize("said", LONE_NAMES)
def test_the_large_model_catches_a_lone_uncommon_name(said: str) -> None:
    large = PresidioPass(CLINIC, model="en_core_web_lg")
    assert large.version == "presidio-2.2.366+en_core_web_lg-3.8.0"
    out = large.redact(said).text
    assert "Ashritha" not in out and "[NAME]" in out


def test_production_uses_the_large_model_and_ci_the_small_one() -> None:
    assert model_name({}) == "en_core_web_lg"
    assert model_name({"PRESIDIO_SPACY_MODEL": "en_core_web_sm"}) == "en_core_web_sm"
    with pytest.raises(ValueError, match="en_core_web_lg"):
        model_name({"PRESIDIO_SPACY_MODEL": "en_core_web_trf"})
    example = (ROOT / ".env.example").read_text()
    assert "PRESIDIO_SPACY_MODEL=en_core_web_lg" in example
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert "PRESIDIO_SPACY_MODEL: en_core_web_sm" in ci


def test_a_missing_model_says_how_to_install_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(presidio_pass, "is_package", lambda _name: False)
    presidio_pass.analyzer.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="--extra large-model"):
            PresidioPass(CLINIC, model="en_core_web_lg").redact("Jordan Testwell here")
    finally:
        presidio_pass.analyzer.cache_clear()


def test_limit_medications_outside_the_list_are_missed() -> None:
    assert "[MEDICAL]" not in PresidioPass(CLINIC).redact("I take hydrochlorothiazide.").text


# -- the batch job, against Postgres --------------------------------------------------------------


@pytest.mark.db
def test_batch_job_writes_redacted_transcripts() -> None:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        pytest.fail("DATABASE_URL not set; run via `make test` after `make up && make seed`")
    call_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "insert into calls (id, customer_id, channel, started_at, ended_at) values (%s, %s, 'phone', %s, %s)",
            (call_id, "clinic-demo", now, now),
        )
        for seq, (role, text) in enumerate(
            [
                ("agent", "Thanks for calling Maple Grove Family Clinic, this is Ava."),
                ("caller", "Jordan Testwell here, my birthday is oh three oh five ninety."),
                ("caller", "[NAME] again."),
            ]
        ):
            conn.execute(
                "insert into transcript_turns (customer_id, call_id, seq, role, text, redacted, spoken_at)"
                " values ('clinic-demo', %s, %s, %s, %s, true, %s)",
                (call_id, seq, role, text, now),
            )
    try:
        summary = run(dsn, limit=1000, customer="clinic-demo")
        assert summary["failed"] == 0
        with psycopg.connect(dsn) as conn:
            rows = conn.execute(
                "select seq, role, text, found, redactor from redacted_transcripts"
                " where call_id = %s order by seq",
                (call_id,),
            ).fetchall()
        assert [(r[0], r[1], r[2]) for r in rows] == [
            (0, "agent", "Thanks for calling Maple Grove Family Clinic, this is Ava."),
            (1, "caller", "[NAME] here, my birthday is [DOB]."),
            (2, "caller", "[NAME] again."),
        ]
        assert rows[1][3] == {"[NAME]": 1, "[DOB]": 1}
        assert rows[0][4] == PresidioPass(CLINIC).version  # the model this run used
        # A second run does nothing for this call: it's done.
        again = run(dsn, limit=1000, customer="clinic-demo")
        assert again["failed"] == 0
        with psycopg.connect(dsn) as conn:
            n = conn.execute(
                "select count(*) from redacted_transcripts where call_id = %s", (call_id,)
            ).fetchone()
        assert n == (3,)
        assert json.dumps(summary)  # the CLI prints this
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute("delete from calls where id = %s", (call_id,))
