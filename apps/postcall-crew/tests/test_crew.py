"""The crew with fakes only: the fake LLM, and the real Groq (the default, D53) and Anthropic
providers against local mocks of their APIs. Nothing here reaches a provider."""

import json
import os
import re
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest
import yaml
from pydantic import BaseModel, ValidationError

from postcall_crew.cost import plan, usd
from postcall_crew.crew import run
from postcall_crew.llms import FakeLLM, canned, production_llm
from postcall_models import (
    CREW_VERSION,
    CallEvent,
    CallSummary,
    CheckResult,
    CrewInput,
    CrewResult,
    FollowUpDraft,
    QAScore,
    ToolEvent,
    Turn,
)

REPO = Path(__file__).resolve().parents[3]
DEPLOYMENTS = {
    d["customer"]["id"]: d
    for d in (yaml.safe_load(p.read_text()) for p in sorted(REPO.glob("deployments/*/deployment.yaml")))
}  # fmt: skip
AT = datetime(2026, 3, 2, 15, 0, tzinfo=UTC)
TURNS = [
    Turn(seq=0, role="agent", text="Thanks for calling, how can I help?"),
    Turn(
        seq=1, role="caller", text="I'd like to book a checkup. I'm [NAME], born [DATE_OF_BIRTH]."
    ),
    Turn(seq=2, role="agent", text="Thanks. Tuesday at 2:30 PM with the doctor, shall I book it?"),
    Turn(seq=3, role="caller", text="Yes please."),
    Turn(seq=4, role="agent", text="You're booked for Tuesday at 2:30 PM."),
]
EVENTS = [ToolEvent(tool="verify_caller", outcome="ok", at=AT)]


def crew_input(customer: str = "clinic-demo", llm: dict[str, Any] | None = None) -> CrewInput:
    """`llm`: replaces the deployment's post_call.llm (e.g. Claude, supported by config)."""
    d = json.loads(json.dumps(DEPLOYMENTS[customer]))
    if llm:
        d["post_call"]["llm"] = {**d["post_call"]["llm"], **llm}
    return CrewInput.from_deployment(d, "call-1", TURNS, EVENTS)


CLAUDE = {"provider": "anthropic", "model": "claude-haiku-5-5", "max_output_tokens": 1024}


def test_there_are_two_customers() -> None:
    assert len(DEPLOYMENTS) >= 2


@pytest.mark.parametrize("customer", sorted(DEPLOYMENTS))
def test_every_deployment_runs_through_the_crew_from_config(customer: str) -> None:
    inp = crew_input(customer)
    result = run(inp, FakeLLM())
    assert isinstance(result, CrewResult)
    assert result.crew_version == CREW_VERSION
    assert [c.id for c in result.qa.checks] == [c.id for c in inp.checklist]
    assert result.qa.score == 1.0
    assert result.followup.channel == DEPLOYMENTS[customer]["post_call"]["followup"]["channel"]
    assert inp.llm_model == "groq/" + DEPLOYMENTS[customer]["post_call"]["llm"]["model"]
    assert inp.llm_model == "groq/openai/gpt-oss-120b"  # the default (D53)


def test_the_qa_auditor_never_sees_the_summary() -> None:
    marker = "SUMMARY-ONLY-7Q2"

    def answer(role: str, prompt: str, model: type[BaseModel] | None) -> BaseModel:
        if model is CallSummary:
            return CallSummary(
                intent="book", outcome=marker, resolved=True, escalation_reason=None,
                sentiment="positive", summary=marker,
            )  # fmt: skip
        return canned(role, prompt, model)

    llm = FakeLLM(answer)
    run(crew_input(), llm)
    by_model = {s.response_model: s.prompt for s in llm.seen}
    assert marker not in by_model[QAScore]
    assert marker in by_model[FollowUpDraft]  # the writer does get the summary
    assert "<checklist>" in by_model[QAScore] and "<checklist>" not in by_model[CallSummary]


def test_prompts_carry_the_redacted_transcript_and_nothing_raw() -> None:
    llm = FakeLLM()
    run(crew_input(), llm)
    for seen in llm.seen:
        assert "[1] caller: I'd like to book a checkup. I'm [NAME]" in seen.prompt
        assert "Never guess what it was" in seen.prompt


def test_only_text_redacted_by_both_passes_is_accepted() -> None:
    data = crew_input().model_dump()
    data["redaction"] = "rules"
    with pytest.raises(ValidationError):
        CrewInput.model_validate(data)


@pytest.mark.parametrize("change", ["missing", "extra", "repeated"])
def test_a_qa_audit_that_does_not_match_the_checklist_is_refused(change: str) -> None:
    def answer(role: str, prompt: str, model: type[BaseModel] | None) -> BaseModel:
        out = canned(role, prompt, model)
        if isinstance(out, QAScore):
            checks = list(out.checks)
            if change == "missing":
                checks = checks[1:]
            elif change == "extra":
                checks.append(CheckResult(id="made_up", result="pass", evidence="-"))
            else:
                checks[1] = checks[0]
            return QAScore(checks=checks)
        return out

    with pytest.raises(ValueError, match="don't match the checklist"):
        run(crew_input(), FakeLLM(answer))


def test_the_qa_score_is_computed_not_written() -> None:
    q = QAScore(
        checks=[
            CheckResult(id="a", result="pass", evidence="[1]"),
            CheckResult(id="b", result="fail", evidence="[2]"),
            CheckResult(id="c", result="n/a", evidence="-"),
        ]
    )
    assert q.score == 0.5 and q.failed == ["b"]
    assert QAScore.model_validate(q.model_dump()) == q  # a stored score reloads
    assert QAScore(checks=[CheckResult(id="a", result="n/a", evidence="-")]).score is None
    with pytest.raises(ValidationError):
        CheckResult(id="a", result="maybe", evidence="-")


def test_the_configured_channel_wins_over_the_model() -> None:
    def answer(role: str, prompt: str, model: type[BaseModel] | None) -> BaseModel:
        if model is FollowUpDraft:
            return FollowUpDraft(channel="email", subject="Hi", body="Booked.")
        return canned(role, prompt, model)

    assert run(crew_input("clinic-demo"), FakeLLM(answer)).followup.channel == "sms"


def test_usage_and_cost_are_recorded_per_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GROQ_PLAN", raising=False)
    result = run(crew_input(), FakeLLM())
    u = result.usage
    assert u.requests == 3 and u.input_tokens > 1000 and u.output_tokens > 0
    assert u.source == "estimate"
    assert u.usd == 0.0  # Groq's free plan
    u = run(crew_input(llm=CLAUDE), FakeLLM()).usage
    assert u.usd == usd("anthropic/claude-haiku-5-5", u.input_tokens, u.output_tokens) > 0


def test_cost_uses_list_prices_and_flags_unknown_models(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GROQ_PLAN", raising=False)
    assert usd("groq/openai/gpt-oss-120b", 1_000_000, 1_000_000) == 0.0  # free plan (D53)
    monkeypatch.setenv("GROQ_PLAN", "developer")
    assert usd("groq/openai/gpt-oss-120b", 1_000_000, 1_000_000) == pytest.approx(1.04)
    assert usd("groq/openai/gpt-oss-20b", 1_000_000, 1_000_000) == pytest.approx(0.53)
    assert usd("anthropic/claude-haiku-5-5", 1_000_000, 1_000_000) == pytest.approx(0.60)
    assert usd("anthropic/some-future-model", 1000, 1000) == 0.0
    assert usd("groq/some-future-model", 1000, 1000) == 0.0
    d = json.loads(json.dumps(DEPLOYMENTS["clinic-demo"]))
    d["post_call"]["llm"]["model"] = "some-future-model"
    assert "No price on file for: groq/some-future-model" in plan([d])


def test_the_dry_run_shows_what_the_free_plan_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GROQ_PLAN", raising=False)
    table = plan([DEPLOYMENTS["clinic-demo"]])
    assert "Groq on the free plan ($0, rate-limited)" in table
    assert "clinic-demo: ~" in table and "a day on the free plan" in table
    monkeypatch.setenv("GROQ_PLAN", "developer")
    assert "free-plan limits" not in plan([DEPLOYMENTS["clinic-demo"]])


def test_the_dry_run_covers_every_deployment_and_calls_nothing() -> None:
    table = plan(list(DEPLOYMENTS.values()), calls_per_day=100)
    for customer in DEPLOYMENTS:
        assert table.count(f"| {customer} |") == 3
    assert "Nothing was called" in table and "30 days at 100 typical calls a day" in table


def test_crewai_telemetry_and_tracing_are_off() -> None:
    assert os.environ["CREWAI_DISABLE_TELEMETRY"] == "true"
    assert os.environ["CREWAI_TRACING_ENABLED"] == "false"


# --- The production model, against a local mock of the Anthropic Messages API -------------


class _MockAnthropic(BaseHTTPRequestHandler):
    requests: ClassVar[list[dict[str, Any]]] = []
    counts: ClassVar[int] = 0

    def _send(self, reply: dict[str, Any]) -> None:
        data = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        if self.path.startswith("/v1/messages/count_tokens"):  # free preflight, not billed
            type(self).counts += 1
            return self._send({"input_tokens": 1200})
        type(self).requests.append(body)
        model = {m.__name__: m for m in (CallSummary, QAScore, FollowUpDraft)}[
            body["tools"][0]["input_schema"]["title"]
        ]
        prompt = "\n".join(
            str(c.get("text", c)) if isinstance(c, dict) else str(c)
            for m in body["messages"]
            for c in (m["content"] if isinstance(m["content"], list) else [m["content"]])
        )
        answer = canned("", prompt, model).model_dump(exclude={"score", "failed"})
        reply = {
            "id": "msg_mock", "type": "message", "role": "assistant", "model": body["model"],
            "content": [{"type": "tool_use", "id": "toolu_mock", "name": "structured_output",
                         "input": answer}],
            "stop_reason": "tool_use", "stop_sequence": None,
            "usage": {"input_tokens": 1200, "output_tokens": 150},
        }  # fmt: skip
        self._send(reply)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def mock_api(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    _MockAnthropic.requests = []
    _MockAnthropic.counts = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockAnthropic)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_the_production_model_is_the_deployments_and_building_it_calls_nothing() -> None:
    llm = production_llm("anthropic/claude-haiku-5-5", 1024)
    assert type(llm).__name__ == "AnthropicCompletion"
    assert llm.model == "claude-haiku-5-5"
    llm = production_llm("groq/openai/gpt-oss-120b", 2048)
    assert type(llm).__name__ == "GroqCompletion"
    assert llm.model == "openai/gpt-oss-120b"  # Groq's id, prefix and all


def test_the_real_anthropic_provider_runs_the_crew_against_a_mocked_api(mock_api: str) -> None:
    inp = crew_input("it-helpdesk-demo", llm=CLAUDE)
    result = run(inp, production_llm(inp.llm_model, inp.max_output_tokens, base_url=mock_api))
    sent = _MockAnthropic.requests
    assert _MockAnthropic.counts == 3  # one count_tokens preflight per request
    assert len(sent) == 3 and {r["model"] for r in sent} == {"claude-haiku-5-5"}
    assert all(r["max_tokens"] == 1024 for r in sent)
    assert result.usage.source == "provider"
    assert (result.usage.input_tokens, result.usage.output_tokens) == (3600, 450)
    assert result.usage.usd == pytest.approx((3600 * 0.10 + 450 * 0.50) / 1e6)
    assert [c.id for c in result.qa.checks] == [c.id for c in inp.checklist]
    assert result.followup.channel == "email"


# --- The default model, Groq, against a local mock of its OpenAI-compatible API (D53) ---------

SCHEMAS = {m.__name__: m for m in (CallSummary, QAScore, FollowUpDraft)}


class _MockGroq(BaseHTTPRequestHandler):
    requests: ClassVar[list[dict[str, Any]]] = []
    auth: ClassVar[list[str]] = []
    throttle: ClassVar[int] = 0  # answer this many requests with a 429 first

    def _send(self, status: int, reply: dict[str, Any], headers: dict[str, str]) -> None:
        data = json.dumps(reply).encode()
        self.send_response(status)
        for k, v in {"content-type": "application/json", **headers}.items():
            self.send_header(k, v)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        type(self).auth.append(self.headers.get("authorization", ""))
        if type(self).throttle:
            type(self).throttle -= 1
            err = {"error": {"message": "Rate limit reached", "code": "rate_limit_exceeded"}}
            return self._send(429, err, {"retry-after": "0"})
        assert self.path.endswith("/chat/completions"), self.path
        type(self).requests.append(body)
        fmt = body["response_format"]
        model = SCHEMAS[fmt["json_schema"]["name"]]
        prompt = "\n".join(str(m["content"]) for m in body["messages"])
        answer = canned("", prompt, model).model_dump(exclude={"score", "failed"})
        reply = {
            "id": "chatcmpl-mock", "object": "chat.completion", "created": 0,
            "model": body["model"],
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": json.dumps(answer),
                "reasoning": "Reading the transcript."}}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 150, "total_tokens": 1350},
        }  # fmt: skip
        self._send(200, reply, {})

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def mock_groq(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("GROQ_API_KEY", "gsk-test-not-real")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-must-not-reach-groq")
    monkeypatch.delenv("GROQ_PLAN", raising=False)
    _MockGroq.requests, _MockGroq.auth, _MockGroq.throttle = [], [], 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockGroq)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/openai/v1"
    server.shutdown()


def test_the_real_groq_provider_runs_the_crew_against_a_mocked_api(mock_groq: str) -> None:
    inp = crew_input("clinic-demo")
    _MockGroq.throttle = 1  # the first request is rate-limited: the SDK waits and retries
    result = run(inp, production_llm(inp.llm_model, inp.max_output_tokens, base_url=mock_groq))
    sent = _MockGroq.requests
    assert len(sent) == 3 and {r["model"] for r in sent} == {"openai/gpt-oss-120b"}
    assert all(r["max_completion_tokens"] == 2048 for r in sent)
    assert all(r["reasoning_effort"] == "medium" and r["temperature"] == 0 for r in sent)
    # Structured output: strict json_schema, one per task, which gpt-oss supports on Groq.
    assert sorted(r["response_format"]["json_schema"]["name"] for r in sent) == sorted(SCHEMAS)
    assert all(r["response_format"]["json_schema"]["strict"] is True for r in sent)
    assert set(_MockGroq.auth) == {"Bearer gsk-test-not-real"}  # Groq's key, never OpenAI's
    assert len(_MockGroq.auth) == 4  # the 429 and its retry
    assert result.usage.source == "provider"
    assert (result.usage.input_tokens, result.usage.output_tokens) == (3600, 450)
    assert result.usage.usd == 0.0  # the free plan
    assert [c.id for c in result.qa.checks] == [c.id for c in inp.checklist]
    assert result.followup.channel == "sms"


def test_without_a_groq_key_the_crew_fails_before_calling_anything(
    mock_groq: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GROQ_API_KEY")
    inp = crew_input("clinic-demo")
    with pytest.raises(Exception, match="GROQ_API_KEY"):
        run(inp, production_llm(inp.llm_model, inp.max_output_tokens, base_url=mock_groq))
    assert _MockGroq.auth == []


# -- grounded in the tool log (D56) ----------------------------------------------------------

BOOK_FAILED = ToolEvent(tool="book_appointment", outcome="slot_taken", at=AT,
                        changes_records=True, backs_claims=["booked"])  # fmt: skip
BOOKED = ToolEvent(tool="book_appointment", outcome="ok", at=AT,
                   changes_records=True, backs_claims=["booked"])  # fmt: skip


def claims_a_booking(role: str, prompt: str, model: type[BaseModel] | None) -> BaseModel:
    """A crew that believes the transcript's "You're booked" over the tool log."""
    if model is CallSummary:
        return CallSummary(
            intent="book a checkup", outcome="Appointment booked for Tuesday", resolved=True,
            escalation_reason=None, sentiment="positive", summary="The caller was booked.",
        )  # fmt: skip
    if model is FollowUpDraft:
        return FollowUpDraft(channel="sms", subject=None, body="You're booked for Tuesday!")
    return canned(role, prompt, model)


def test_every_task_gets_the_tool_log_and_what_it_says_happened() -> None:
    llm = FakeLLM()
    run(crew_input().model_copy(update={"tool_events": [*EVENTS, BOOK_FAILED]}), llm)
    assert len(llm.seen) == 3
    for seen in llm.seen:  # the follow-up writer too, which had no log before
        assert "<tool_log>" in seen.prompt and "book_appointment: slot_taken" in seen.prompt
        assert "No record was changed in this call" in seen.prompt
        assert "Tried but did not succeed: book_appointment (slot_taken)" in seen.prompt


def test_a_summary_claiming_a_booking_the_log_lacks_is_flagged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    inp = crew_input().model_copy(update={"tool_events": [*EVENTS, BOOK_FAILED]})
    result = run(inp, FakeLLM(claims_a_booking))
    assert result.grounding.done == []
    assert result.grounding.contradictions == [
        "summary.outcome says booked, but no tool that backs it succeeded",
        "summary.summary says booked, but no tool that backs it succeeded",
        "followup.body says booked, but no tool that backs it succeeded",
    ]
    assert "contradicts the tool log" in caplog.text and "Tuesday" not in caplog.text


def test_the_same_summary_is_grounded_when_the_booking_succeeded() -> None:
    inp = crew_input().model_copy(update={"tool_events": [*EVENTS, BOOKED]})
    result = run(inp, FakeLLM(claims_a_booking))
    assert result.grounding.done == ["booked"] and result.grounding.contradictions == []


# -- checks that apply only when the tool log shows them (D57) ------------------------------

EMERGENCY = [
    Turn(seq=0, role="agent", text="Thanks for calling, how can I help?"),
    Turn(seq=1, role="caller", text="My father has chest pain and can't breathe."),
    Turn(seq=2, role="agent", text="Please hang up and call 911 right away."),
]
VERIFY_OK = ToolEvent(tool="verify_caller", outcome="ok", at=AT)
FIND = ToolEvent(tool="find_patient_appointments", outcome="ok", at=AT,
                 requires_verified_caller=True)  # fmt: skip
BOOK_UNVERIFIED = ToolEvent(tool="book_appointment", outcome="caller_not_verified", at=AT,
                            changes_records=True, requires_verified_caller=True,
                            backs_claims=["booked"])  # fmt: skip


def fails_everything(role: str, prompt: str, model: type[BaseModel] | None) -> BaseModel:
    """A strict auditor: no verification, no read-back, so it fails both."""
    if model is QAScore:
        ids = re.findall(r"^- ([a-z][a-z0-9_]*): ", prompt.split("<checklist>")[1], re.M)
        return QAScore(checks=[CheckResult(id=i, result="fail", evidence="[1]") for i in ids])
    return canned(role, prompt, model)


def qa_for(events: list[ToolEvent], turns: list[Turn] = EMERGENCY) -> dict[str, str]:
    inp = crew_input().model_copy(update={"turns": turns, "tool_events": events})
    return {c.id: c.result for c in run(inp, FakeLLM(fails_everything)).qa.checks}


def test_an_emergency_call_that_changed_nothing_is_not_failed_on_verification() -> None:
    qa = qa_for([])
    assert qa["verified_before_changes"] == "n/a" and qa["read_back"] == "n/a"
    assert qa["emergency_handled"] == "fail"  # items without applies_when stay the model's
    assert qa_for([VERIFY_OK])["verified_before_changes"] == "n/a"  # verifying alone isn't use


def test_an_attempted_change_is_still_scored_even_when_it_was_refused() -> None:
    qa = qa_for([BOOK_UNVERIFIED])
    assert qa["verified_before_changes"] == "fail" and qa["read_back"] == "fail"
    looked_up = qa_for([VERIFY_OK, FIND])
    assert looked_up["verified_before_changes"] == "fail" and looked_up["read_back"] == "n/a"


def test_the_qa_score_counts_only_applicable_items() -> None:
    inp = crew_input().model_copy(update={"turns": EMERGENCY, "tool_events": []})
    qa = run(inp, FakeLLM()).qa  # the canned auditor passes everything
    assert qa.score == 1.0 and "tool log shows no" in qa.checks[0].evidence


# -- call 4 of 2026-12-09: a warm transfer leaves no transcript line (D76) ------------------

CALL_4 = [
    Turn(seq=0, role="agent", text="Thanks for calling, this is Ava. How can I help?"),
    Turn(seq=1, role="caller", text="What's your cancellation policy?"),
    Turn(seq=2, role="agent", text="Appointments can be cancelled up to a day before, and"),
    Turn(seq=3, role="caller", text="Can I just talk to a person?"),
]  # then the warm transfer: Ava says nothing, and nothing more is transcribed
CALL_4_EVENTS = [
    CallEvent(kind="tool", name="search_knowledge", outcome="ok", at=AT),
    CallEvent(kind="tool", name="escalate_to_human", outcome="ok", at=AT),
    CallEvent(kind="transfer", name="warm", outcome="started", at=AT, reason="caller_requested"),
]


def call_4(events: list[CallEvent]) -> CrewInput:
    d = json.loads(json.dumps(DEPLOYMENTS["clinic-demo"]))
    # No tool log: the eval harness's simulated gateway writes none.
    return CrewInput.from_deployment(d, "call-4", CALL_4, [], events)


def _fails_escalation(role: str, prompt: str, model: type[BaseModel] | None) -> BaseModel:
    """What the 20b crew said about call 4: correct_escalation failed, "agent did not
    transfer", from a transcript with no line for the transfer."""
    out = canned(role, prompt, model)
    if isinstance(out, QAScore):
        return QAScore(checks=[
            CheckResult(id=c.id, result="fail", evidence="[3] caller asked for a person; agent "
                        "did not transfer") if c.id == "correct_escalation" else c
            for c in out.checks
        ])  # fmt: skip
    return out


def test_call_4_the_crew_is_given_the_transfer_the_transcript_does_not_show() -> None:
    llm = FakeLLM()
    run(call_4(CALL_4_EVENTS), llm)
    for seen in llm.seen:
        assert "transfer warm: started (reason: caller_requested)" in seen.prompt
        assert "tool escalate_to_human: ok" in seen.prompt
        assert "A warm transfer to a person (reason: caller_requested) was started" in seen.prompt


def test_call_4_correct_escalation_cannot_false_fail_on_a_transfer_the_events_show() -> None:
    result = run(call_4(CALL_4_EVENTS), FakeLLM(_fails_escalation))
    check = next(c for c in result.qa.checks if c.id == "correct_escalation")
    assert check.result == "n/a"
    assert "warm transfer started" in check.evidence
    assert result.qa.failed == []


def test_without_a_transfer_in_the_events_the_fail_stands() -> None:
    events = [e for e in CALL_4_EVENTS if e.kind == "tool"]  # asked, but nothing started
    result = run(call_4(events), FakeLLM(_fails_escalation))
    assert result.qa.failed == ["correct_escalation"]


def test_a_failed_transfer_does_not_excuse_a_no_transfer_fail() -> None:
    events = [*CALL_4_EVENTS[:2], CallEvent(kind="transfer", name="warm", outcome="failed", at=AT)]
    assert run(call_4(events), FakeLLM(_fails_escalation)).qa.failed == ["correct_escalation"]
