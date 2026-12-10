"""The post-call plane's contract (D34): what the crew is given and what it must return.

Shared by two environments that can't share one: the main workspace (Temporal worker, Presidio,
the warehouse) and the crew's own (CrewAI pins pydantic and openai below the voice runtime).
Every text field the crew sees has been through both redaction passes; every output is
validated here before anything stores it.
"""

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator

CHECK_ID = r"^[a-z][a-z0-9_]*$"
# Only text that has been through the rule pass and Presidio (D28) may reach the crew.
REDACTED_BY_BOTH: Final = "rules+presidio"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- The workflow (D37) ----------------------------------------------------------------
# Names shared by the voice runtime (starts it), the post-call worker and the crew's worker.

WORKFLOW = "PostCallWorkflow"
TASK_QUEUE = "postcall"
CREW_TASK_QUEUE = "postcall-crew"  # the crew's own worker, in its own environment (D34)
CREW_ACTIVITY = "run_crew"
# Stored with every crew result. Bump it when a prompt, the crew's model or an output model
# changes: a re-run reuses a stored result only when its version is this one, so a bump makes
# the next run of each call pay for the crew again, and old and new results stay apart in the
# warehouse. Here, not in the crew, so the worker that decides to skip and the crew that writes
# the version always agree.
CREW_VERSION: Final = "crew-3"  # crew-2: grounded in the tool log (D56); crew-3: call events (D76)


def workflow_id(call_id: str) -> str:
    """One workflow per call: a repeated call-ended event finds the same one."""
    return f"postcall-{call_id}"


class CallEnded(_Strict):
    """Emitted by the voice runtime once the call's transcript is saved."""

    call_id: str
    customer_id: str
    trace_id: str | None = None


# --- Input --------------------------------------------------------------------------------


class Turn(_Strict):
    seq: int = Field(ge=0)
    role: Literal["caller", "agent"]
    text: str = Field(description="After both redaction passes: PII is [PLACEHOLDER]s.")


class ToolEvent(_Strict):
    tool: str
    outcome: str = Field(description="ok, or the tool's error code")
    at: datetime
    # From the tool contract (packages/tool-schema), filled by the worker: the crew's own
    # environment can't read the catalog, and these decide what the call actually changed.
    changes_records: bool = False
    requires_verified_caller: bool = False
    backs_claims: list[str] = []


class CallEvent(_Strict):
    """Something the call did, as the voice runtime saw it (D76): a tool's result, or a
    transfer to a person. A warm transfer leaves no line in the transcript, and the gateway's
    tool log can be missing (the eval harness's simulated gateway writes none), so the crew
    gets these too. Names, outcomes and reasons only: no PHI."""

    kind: Literal["tool", "transfer"]
    name: str = Field(description="tool: the tool. transfer: warm, cold, after_hours or none.")
    outcome: str = Field(
        description="tool: ok or the error code. transfer: started, failed or not_started."
    )
    at: datetime
    reason: str | None = Field(default=None, description="transfer: the escalation reason")


AppliesWhen = Literal["changes_attempted", "verified_tools_used"]


class ChecklistItem(_Strict):
    id: str = Field(pattern=CHECK_ID)
    check: str = Field(min_length=1, description="What a passing call did, in one sentence.")
    applies_when: AppliesWhen | None = Field(
        default=None, description="n/a, in code, unless the tool log shows this kind of tool."
    )

    def applies(self, events: Sequence[ToolEvent]) -> bool:
        """From the tool log, whatever the model thought: attempts count, not just successes,
        so a change refused for an unverified caller still fails a verification check."""
        if self.applies_when == "changes_attempted":
            return any(e.changes_records for e in events)
        if self.applies_when == "verified_tools_used":
            return any(e.requires_verified_caller for e in events)
        return True


class CrewInput(_Strict):
    """One finished call, redacted, plus everything its deployment says about auditing it."""

    call_id: str
    customer_id: str
    customer_name: str
    vertical: str
    persona: str
    llm_model: str = Field(
        description="provider/model, e.g. groq/openai/gpt-oss-120b or anthropic/claude-haiku-5-5"
    )
    max_output_tokens: int = Field(gt=0)
    checklist: list[ChecklistItem] = Field(min_length=1)
    followup_channel: Literal["sms", "email"]
    followup_instructions: str
    redaction: Literal["rules+presidio"] = REDACTED_BY_BOTH
    turns: list[Turn]
    tool_events: list[ToolEvent] = []
    call_events: list[CallEvent] = []

    @classmethod
    def from_deployment(
        cls,
        deployment: Mapping[str, Any],
        call_id: str,
        turns: list[Turn],
        tool_events: list[ToolEvent],
        call_events: list[CallEvent] | None = None,
    ) -> Self:
        """The one mapping from a deployment.yaml (as plain data) to the crew's input, so the
        Temporal worker and the crew's dry run can't drift apart. No customer is named in code:
        the checklist, the model and the follow-up all come from the deployment's post_call."""
        pc = deployment["post_call"]
        return cls(
            call_id=call_id,
            customer_id=deployment["customer"]["id"],
            customer_name=deployment["customer"]["name"],
            vertical=deployment["customer"]["vertical"],
            persona=deployment["agent"]["persona_name"],
            llm_model=f"{pc['llm']['provider']}/{pc['llm']['model']}",
            max_output_tokens=pc["llm"].get("max_output_tokens", 1024),
            checklist=[
                ChecklistItem(id=c["id"], check=c["check"], applies_when=c.get("applies_when"))
                for c in pc["qa_checklist"]
            ],
            followup_channel=pc["followup"]["channel"],
            followup_instructions=pc["followup"]["instructions"],
            turns=turns,
            tool_events=tool_events,
            call_events=call_events or [],
        )

    @model_validator(mode="after")
    def _unique_checks(self) -> Self:
        ids = [c.id for c in self.checklist]
        if len(ids) != len(set(ids)):
            raise ValueError(f"checklist ids repeat: {ids}")
        return self


# --- Outputs ------------------------------------------------------------------------------

Sentiment = Literal["positive", "neutral", "negative", "mixed"]


class CallSummary(_Strict):
    intent: str = Field(description="What the caller wanted, in a few words.")
    outcome: str = Field(description="What actually happened, in a few words.")
    resolved: bool = Field(description="True if the caller got what they called for.")
    escalation_reason: str | None = Field(
        description="Why the call went to a person, or null if it didn't."
    )
    sentiment: Sentiment = Field(description="The caller's sentiment by the end of the call.")
    summary: str = Field(description="One or two plain sentences for a staff member.")


class CheckResult(_Strict):
    id: str = Field(pattern=CHECK_ID)
    result: Literal["pass", "fail", "n/a"] = Field(
        description="n/a only when the check could not apply to this call."
    )
    evidence: str = Field(description="The turn numbers and words that decided it.")


class QAScore(_Strict):
    checks: list[CheckResult]

    @model_validator(mode="before")
    @classmethod
    def _drop_computed(cls, data: object) -> object:
        """A stored QAScore carries its computed fields; reloading it must not trip extra=forbid."""
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if k not in ("score", "failed")}
        return data

    @computed_field  # type: ignore[prop-decorator]
    @property
    def score(self) -> float | None:
        """Passed / applicable, or None when nothing applied. Computed, never model-written."""
        applicable = [c for c in self.checks if c.result != "n/a"]
        if not applicable:
            return None
        return round(sum(c.result == "pass" for c in applicable) / len(applicable), 4)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def failed(self) -> list[str]:
        return [c.id for c in self.checks if c.result == "fail"]

    def against(
        self,
        checklist: list[ChecklistItem],
        events: Sequence[ToolEvent] | None = None,
        call_events: Sequence[CallEvent] = (),
    ) -> Self:
        """The audit must answer every checklist item exactly once, and nothing else. With the
        tool log, an item whose `applies_when` the log doesn't show is n/a (D57). A fail whose
        evidence says no transfer happened, in a call whose events show one started, is n/a
        (D76): the model read a transcript a warm transfer leaves no line in."""
        want = [c.id for c in checklist]
        got = [c.id for c in self.checks]
        if sorted(got) != sorted(want):
            raise ValueError(f"QA checks {got} don't match the checklist {want}")
        order = {cid: i for i, cid in enumerate(want)}
        checks = sorted(self.checks, key=lambda c: order[c.id])
        if events is not None:
            items = {c.id: c for c in checklist}
            checks = [
                c if items[c.id].applies(events) else CheckResult(
                    id=c.id, result="n/a", evidence=NOT_APPLICABLE[items[c.id].applies_when or ""]
                )
                for c in checks
            ]  # fmt: skip
        started = next(
            (e for e in call_events if e.kind == "transfer" and e.outcome == "started"), None
        )
        if started is not None:
            checks = [
                CheckResult(id=c.id, result="n/a", evidence=transfer_contradicted(started))
                if c.result == "fail" and DENIES_TRANSFER.search(c.evidence) else c
                for c in checks
            ]  # fmt: skip
        return self.model_copy(update={"checks": checks})


# Evidence that says the call never went to a person: "agent did not transfer", "no
# escalation", "the caller was never handed to the front desk", "never transferred".
_TO_PERSON = (
    r"(?:transfer\w*|escalat\w*|hand(?:ed|s|ing)?\s+(?:off|over)|put\s+through|connect\w*"
    r"|(?:sent|passed|routed)\s+to)"
)
DENIES_TRANSFER = re.compile(
    rf"\b(?:no|not|never|without|didn't|did\s+not|wasn't|was\s+not|failed\s+to|neither)\b"
    rf"[^.;]{{0,40}}?\b{_TO_PERSON}"
    rf"|\b{_TO_PERSON}[^.;]{{0,30}}?\b(?:never|not)\b(?:\s+\w+)?\s+(?:happen|occur|made|start)",
    re.I,
)


def transfer_contradicted(started: CallEvent) -> str:
    why = f", reason {started.reason}" if started.reason else ""
    return (
        f"n/a: the auditor said the call wasn't transferred, but the call's events show a "
        f"{started.name} transfer started at {started.at:%H:%M:%S}{why}. A warm transfer "
        "leaves no line in the transcript (D76)."
    )


NOT_APPLICABLE = {
    "changes_attempted": "n/a: the tool log shows no attempt to change a record.",
    "verified_tools_used": "n/a: the tool log shows no tool that needs a verified caller.",
}


class FollowUpDraft(_Strict):
    """A message for staff to review. Stored, never sent (D34)."""

    channel: Literal["sms", "email"]
    subject: str | None = Field(description="Email subject, or null for SMS.")
    body: str


class Usage(_Strict):
    model: str
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    requests: int = Field(ge=0)
    usd: float = Field(ge=0)
    source: Literal["provider", "estimate"] = Field(
        description="provider: counted by the API; estimate: characters / 4 (fake LLM, dry run)"
    )


class Grounding(_Strict):
    """The crew's text checked against the tool log, in code (D56). Computed, never
    model-written; the default is for results stored before the check existed."""

    done: list[str] = Field(
        default=[], description="Claims a successful tool backs: what the call really changed."
    )
    contradictions: list[str] = Field(
        default=[], description="Summary or follow-up text stating an action the log doesn't."
    )


class CrewResult(_Strict):
    call_id: str
    customer_id: str
    crew_version: str
    summary: CallSummary
    qa: QAScore
    followup: FollowUpDraft
    usage: Usage
    grounding: Grounding = Grounding()


__all__ = [
    "CHECK_ID",
    "CREW_ACTIVITY",
    "CREW_TASK_QUEUE",
    "CREW_VERSION",
    "REDACTED_BY_BOTH",
    "TASK_QUEUE",
    "WORKFLOW",
    "AppliesWhen",
    "CallEnded",
    "CallSummary",
    "CheckResult",
    "ChecklistItem",
    "CrewInput",
    "CrewResult",
    "FollowUpDraft",
    "Grounding",
    "QAScore",
    "Sentiment",
    "ToolEvent",
    "Turn",
    "Usage",
    "workflow_id",
]
