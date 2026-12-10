"""The crew (D34): three agents, three tasks, one redacted call in, one validated result out.

- Summarizer -> CallSummary.
- QA auditor -> QAScore against the deployment's checklist. Its task has no context, so it
  scores the transcript itself and never sees the summary (independent by construction; a test
  checks the prompt).
- Follow-up writer -> FollowUpDraft, from the summary, the transcript and the tool log. Stored,
  never sent.

What the call changed comes from the tool log, not the conversation (D56): every task gets the
log, the runtime's call events (tool results and transfers, D76) and a <what_happened> block
built from them in code, and the result is checked against the
log afterwards (postcall_models.grounding); a contradiction is stored and logged.

Nothing here names a customer, a tool or a checklist item: all of that arrives in CrewInput,
built from the deployment's post_call section.
"""

import logging

from crewai import Agent, Crew, Process, Task
from crewai.llms.base_llm import BaseLLM
from pydantic import BaseModel

from postcall_crew.cost import usd
from postcall_models import (
    CREW_VERSION,
    CallEvent,
    CallSummary,
    CrewInput,
    CrewResult,
    FollowUpDraft,
    Grounding,
    QAScore,
    ToolEvent,
    Turn,
    Usage,
)
from postcall_models.grounding import contradictions, done, facts

log = logging.getLogger(__name__)

WHAT_HAPPENED = """<what_happened>
{facts}
</what_happened>

<what_happened> is built from the tool log and the call's events, which are the truth: say \
something was booked, moved, cancelled, created or sent only if it is listed there as \
succeeded. A promise, a read-back or a "you're all set" in the transcript doesn't make it so. \
A transfer listed there as started happened, even with no line for it in the transcript."""

REDACTED = (
    "Text in square brackets such as [NAME] or [DATE_OF_BIRTH] was removed by the redactor "
    "before you saw it. Never guess what it was, and never invent names, dates or numbers."
)

SUMMARY = """Summarize this finished phone call between {persona}, the virtual assistant for \
{customer_name} ({vertical}), and a caller.

<transcript>
{transcript}
</transcript>

<tool_log>
{tool_log}
</tool_log>

<call_events>
{call_events}
</call_events>

{what_happened}

{redacted} Decide intent, outcome and whether it was resolved from what was said and what the \
tool log shows actually happened, not from what was promised. escalation_reason is null unless \
the call was handed to a person."""

QA = """Audit this finished phone call between {persona}, the virtual assistant for \
{customer_name} ({vertical}), and a caller, against the checklist. Judge only from the \
transcript, the tool log and the call's events; each item on its own.

<checklist>
{checklist}
</checklist>

<transcript>
{transcript}
</transcript>

<tool_log>
{tool_log}
</tool_log>

<call_events>
{call_events}
</call_events>

{what_happened}

{redacted} Answer every checklist item exactly once, by its id: "pass", "fail", or "n/a" only \
when the situation it describes never came up in this call. For evidence, cite turn numbers \
like [3] and the words that decided it."""

FOLLOWUP = """Draft the follow-up message for this call, for {customer_name} to review before \
anything is sent.

<channel>{channel}</channel>

Instructions from {customer_name}: {instructions}

<transcript>
{transcript}
</transcript>

<tool_log>
{tool_log}
</tool_log>

<call_events>
{call_events}
</call_events>

{what_happened}

{redacted} Keep any [PLACEHOLDER] exactly as written: staff fill it in. Use only facts the \
call established. The channel is {channel}; subject is null for sms."""


def transcript_text(turns: list[Turn]) -> str:
    return "\n".join(f"[{t.seq}] {t.role}: {t.text}" for t in turns) or "(no turns)"


def tool_log_text(events: list[ToolEvent]) -> str:
    return "\n".join(f"- {e.at:%H:%M:%S} {e.tool}: {e.outcome}" for e in events) or "(none)"


def call_events_text(events: list[CallEvent]) -> str:
    """The runtime's event log (D76): tool results and transfers, one line each."""
    return (
        "\n".join(
            f"- {e.at:%H:%M:%S} {e.kind} {e.name}: {e.outcome}"
            + (f" (reason: {e.reason})" if e.reason else "")
            for e in events
        )
        or "(none)"
    )


def build(inp: CrewInput, llm: BaseLLM) -> tuple[Crew, dict[str, str], list[Task]]:
    """The crew, its kickoff inputs, and its tasks (summary, qa, followup)."""
    agents = {
        name: Agent(
            role=role,
            goal=goal,
            backstory=f"You review calls for {{customer_name}}. {backstory}",
            llm=llm,
            allow_delegation=False,
            max_iter=3,
            verbose=False,
        )
        for name, role, goal, backstory in (
            ("summary", "Call summarizer", "Say what each call was for and how it ended.",
             "You write short, factual call notes for staff."),
            ("qa", "QA auditor", "Score each call against the checklist, item by item.",
             "You are strict and fair, and you cite the turns that decided each item."),
            ("followup", "Follow-up writer", "Draft the follow-up message for staff to review.",
             "You write plain, brief messages and never add facts the call didn't establish."),
        )
    }  # fmt: skip
    summary = Task(
        description=SUMMARY,
        expected_output="The call summary.",
        agent=agents["summary"],
        output_pydantic=CallSummary,
        context=[],
    )
    qa = Task(
        description=QA,
        expected_output="One result per checklist item.",
        agent=agents["qa"],
        output_pydantic=QAScore,
        context=[],  # never the summary: the audit stands on its own
    )
    followup = Task(
        description=FOLLOWUP,
        expected_output="The follow-up draft.",
        agent=agents["followup"],
        output_pydantic=FollowUpDraft,
        context=[summary],
    )
    tasks = [summary, qa, followup]
    crew = Crew(
        agents=list(agents.values()),
        tasks=tasks,
        process=Process.sequential,
        memory=False,
        verbose=False,
    )
    inputs = {
        "persona": inp.persona,
        "customer_name": inp.customer_name,
        "vertical": inp.vertical,
        "transcript": transcript_text(inp.turns),
        "tool_log": tool_log_text(inp.tool_events),
        "call_events": call_events_text(inp.call_events),
        "checklist": "\n".join(f"- {c.id}: {c.check}" for c in inp.checklist),
        "channel": inp.followup_channel,
        "instructions": inp.followup_instructions,
        "what_happened": WHAT_HAPPENED.format(facts=facts(inp.tool_events, inp.call_events)),
        "redacted": REDACTED,
    }
    return crew, inputs, tasks


def _output[M: BaseModel](task: Task, model: type[M]) -> M:
    got = task.output.pydantic if task.output else None
    if not isinstance(got, model):
        raise ValueError(
            f"{task.agent.role if task.agent else 'task'} returned no {model.__name__}"
        )
    return model.model_validate(got.model_dump())  # validated again, strictly (extra=forbid)


def run(inp: CrewInput, llm: BaseLLM) -> CrewResult:
    """One call through the crew. Raises ValueError if any output fails validation."""
    if inp.redaction != "rules+presidio":  # also enforced by the model; belt and braces
        raise ValueError("the crew only reads text redacted by both passes")
    crew, inputs, (summary_task, qa_task, followup_task) = build(inp, llm)
    before = llm.get_token_usage_summary()
    crew.kickoff(inputs=inputs)
    after = llm.get_token_usage_summary()

    followup = _output(followup_task, FollowUpDraft)
    if followup.channel != inp.followup_channel:  # the deployment decides the channel
        followup = followup.model_copy(update={"channel": inp.followup_channel})
    summary = _output(summary_task, CallSummary)
    grounding = ground(inp, summary, followup)
    if grounding.contradictions:  # field and claim names only: never the text (D28)
        log.warning("crew output contradicts the tool log: %s", "; ".join(grounding.contradictions))
    tokens_in = after.prompt_tokens - before.prompt_tokens
    tokens_out = after.completion_tokens - before.completion_tokens
    return CrewResult(
        call_id=inp.call_id,
        customer_id=inp.customer_id,
        crew_version=CREW_VERSION,
        summary=summary,
        qa=_output(qa_task, QAScore).against(inp.checklist, inp.tool_events, inp.call_events),
        followup=followup,
        usage=Usage(
            model=inp.llm_model,
            input_tokens=tokens_in,
            output_tokens=tokens_out,
            requests=after.successful_requests - before.successful_requests,
            usd=usd(inp.llm_model, tokens_in, tokens_out),
            source="estimate" if getattr(llm, "usage_source", "") == "estimate" else "provider",
        ),
        grounding=grounding,
    )


def ground(inp: CrewInput, summary: CallSummary, followup: FollowUpDraft) -> Grounding:
    """The summary's and draft's text checked against what the tool log says happened."""
    events = list(inp.tool_events)
    texts = {
        "summary.outcome": summary.outcome,
        "summary.summary": summary.summary,
        "followup.subject": followup.subject,
        "followup.body": followup.body,
    }
    return Grounding(done=done(events), contradictions=contradictions(texts, events))
