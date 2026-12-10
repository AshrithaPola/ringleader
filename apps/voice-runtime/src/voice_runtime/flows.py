"""The call as a conversation graph (Pipecat Flows), built from deployment.yaml.

Every deployment describes its own graph in `flow:` (D26, D31); the runtime has no built-in
one and no customer-specific code (a test fails if any appears). BaseFlow holds what every graph
shares: escalation, transfers, the briefing, keyword escalation and the verification gate.
ConfigFlow builds the deployment's nodes on top of it.

In every graph: any node -> escalate_to_human -> transfer | after_hours | no_transfer, and any
caller turn naming an escalation keyword -> transfer (emergency), in code.

Each node exposes only the tools it lists. The rules that matter are in code, matching the
gateway (D23), not only in prompts:
- Nodes that need a verified caller can only be built once this call's state says so
  (`_require_verified` raises otherwise), and only a verification tool's handler sets that.
- A choice can only pick an id the gateway offered in this call (`offers` + `pick`), and the
  tools that change records take those ids from code (`fill`), never from the LLM.
- A node's `readback` is said by the runtime from the chosen items (the gateway's data), and
  its `confirm` tools run only after the caller's reply to it is a clear yes (readback.py).
- A verification tool's name fields take the caller's spelling over what the LLM heard.
- A node's `day_search` runs the search itself once the caller names a day, and the runtime
  says the times found (D63); with `offered_times_only`, the guardrail lets the model say only
  dates and times this call offered.
"""

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from loguru import logger
from opentelemetry import context as otel_context
from opentelemetry.trace import Span
from pipecat.flows import FlowArgs, FlowManager, FlowsFunctionSchema, NodeConfig
from pipecat.frames.frames import TTSSpeakFrame

from voice_runtime.compliance import opening
from voice_runtime.config import Deployment
from voice_runtime.config.models import FlowNode, FlowOffer
from voice_runtime.gateway import GatewayClient, catalog
from voice_runtime.guardrail import Evidence
from voice_runtime.hours import is_open
from voice_runtime.knowledge import Embedder, local_embedder
from voice_runtime.observability import PREFETCH, TRANSFERS, TURN_LATENCY
from voice_runtime.pipeline import system_prompt
from voice_runtime.readback import (
    confirmed,
    match_time,
    nearest_line,
    offer_line,
    only_yes,
    prefer_spelling,
    render,
    spoken_day,
)
from voice_runtime.redaction import PLACEHOLDERS, redactor_for
from voice_runtime.spoken_dates import named_day
from voice_runtime.tools import call_tool, llm_parameters, name_fields
from voice_runtime.tracing import tracer
from voice_runtime.turn_taking import asks_to_wait

PREFETCH_TIMEOUT_S = 3.0  # it only matters if it's back before verification, which takes longer
Transfer = Callable[[str], Awaitable[None]]  # cold: say this line, then dial the front desk
WarmTransfer = Callable[[str], Awaitable[None]]  # warm: brief the front desk with this summary

GOODBYE = "Thanks for calling. Goodbye!"
NO_TRANSFER = (
    "Tell the caller you can't connect them from here, give them the front desk's message "
    "below, and offer to help with anything else. Front desk: {{ handoff_message }}"
)
DEFAULT_EMERGENCY = "Tell the caller to hang up and call 911 now."
REASONS = {
    "caller_requested": "asked to speak with someone",
    "verification_failed": "could not be verified",
    "emergency": "reported an emergency",
    "cannot_help": "needs help I couldn't give",
    "other": "needs a person",
}
SPOKEN_PLACEHOLDERS = {
    "[NAME]": "the caller",
    "[DOB]": "their date of birth",
    "[PHONE]": "a phone number",
    "[EMAIL]": "an email address",
    "[ADDRESS]": "an address",
    "[EMPLOYEE_ID]": "their employee ID",
}


# Said before a write that waits for an operator's approval (assisted rollout, D46).
HOLD_LINE = "One moment while I check that with the team."
NOTE_CHARS = 200  # a choice's note, as long as book_appointment's reason may be (D69)
ONLY_FROM_PASSAGES = (
    "These are the closest passages, which may not be about the question. Answer only what one "
    "of them says. If none answers it, say you don't have that information and offer to "
    "connect the caller with the front desk. Never guess a policy."
)
NOT_THE_END = (
    "The caller asked you to wait, not to end the call. Say you're listening and let them speak."
)


class FlowGateError(RuntimeError):
    """A node was requested that the call hasn't earned (e.g. booking before verification)."""


def _task(text: str) -> list[dict[str, str]]:
    return [{"role": "developer", "content": text}]


def _result(**fields: Any) -> dict[str, Any]:
    return fields


class BaseFlow:
    """What every graph shares. Builds nodes for one call; state lives in flow_manager.state."""

    def __init__(
        self,
        d: Deployment,
        client: GatewayClient,
        *,
        transfer: Transfer | None = None,
        warm_transfer: WarmTransfer | None = None,
        now: Callable[[], datetime] | None = None,
        embedder: Embedder | None = None,
    ) -> None:
        self.d, self.client = d, client
        self._embedder = embedder
        # Ids and categories for the agent turn being spoken (Transcript.note); set by the pipeline.
        self.on_note: Callable[[str, Any], None] | None = None
        # Lines spoken straight to TTS, for the transcript (text, kind).
        self.on_spoken: Callable[[str, str], Any] | None = None
        # Tool results and transfers (kind, name, outcome, reason), for the crew (D76).
        self.on_event: Callable[..., Any] | None = None
        self.transfer, self.warm_transfer = transfer, warm_transfer
        self._now = now or (lambda: datetime.now(ZoneInfo(d.business_hours.timezone)))
        # What this call has established, for the output guardrail (D39).
        self.evidence = Evidence(d, self._now())
        self._keywords = [
            k.lower().replace("\u2019", "'") for k in d.escalation.triggers.keywords or []
        ]
        self._enabled = set(d.tools.enabled)
        # What the caller said, kept only so the briefing's redaction can learn their name.
        self._heard: list[str] = []
        self._failed: set[tuple[str, str]] = set()  # verification tries that failed (D62)
        # Work that must not run inside the pipeline (see on_caller_turn and _escalate).
        self._tasks: set[asyncio.Task[None]] = set()
        # The caller-number lookup (D41): a task started with the greeting; its result stays
        # out of the LLM's sight until verification names the same record.
        self._prefetch_task: asyncio.Task[dict[str, Any] | None] | None = None
        # Node spans are children of whatever span the flow was made in (the call, D27).
        self._trace_parent = otel_context.get_current()
        self._node_span: Span | None = None

    def on_node_entered(self, name: str) -> None:
        if self._node_span is not None:
            self._node_span.end()
        self._node_span = tracer().start_span(
            f"flow.node {name}", context=self._trace_parent, attributes={"flow.node": name}
        )

    def close(self) -> None:
        if self._prefetch_task is not None and not self._prefetch_task.done():
            self._prefetch_task.cancel()
        if self._node_span is not None:
            self._node_span.end()
            self._node_span = None

    # -- set-up ----------------------------------------------------------------------------

    def global_functions(self) -> list[FlowsFunctionSchema]:
        functions = []
        if "escalate_to_human" in self._enabled:
            functions.append(self._escalate_schema())
        if "search_knowledge" in self._enabled:
            functions.append(self._search_schema())
        return functions

    def initial_state(self, fm: FlowManager) -> None:
        fm.state.update(
            verified=False,
            request_label=None,  # what the caller wants, in words, for the transfer briefing
            escalated=False,
            handoff_message=self.d.escalation.handoff_message,
        )

    def initial_node(self) -> NodeConfig:
        raise NotImplementedError

    async def on_caller_turn(self, fm: FlowManager, text: str) -> None:
        """Escalation keywords ("chest pain") go to a person from any node, whatever the LLM does.

        Called from the user aggregator's turn event, so the work runs as a task and this
        returns at once: nothing here waits on the pipeline (D24).
        """
        self._heard.append(text)
        if self.is_emergency(text):
            await self.emergency(fm)

    async def emergency(self, fm: FlowManager) -> None:
        """An escalation keyword was heard. Called from the turn event and from ChoiceShortcut
        (whichever sees the turn first) and safe to call twice: the emergency line is said once
        and the transfer starts once. Nothing here waits on the pipeline (D24): queue_frame only
        queues, and the escalation runs as a task."""
        line = self.d.escalation.emergency_line
        if line and not fm.state.get("emergency_said"):
            # First, before verification, booking or the transfer, even mid-transfer (D75).
            # The turn's LLM run is dropped by ChoiceShortcut, so nothing is said before it.
            fm.state["emergency_said"] = True
            logger.warning(
                "escalation keyword heard; saying the emergency line", node=fm.current_node
            )
            await fm.worker.queue_frame(TTSSpeakFrame(line, append_to_context=False))
            if self.on_spoken is not None:
                self.on_spoken(line, "emergency")
        if fm.state.get("escalated"):
            return
        fm.state["escalated"] = True
        logger.warning("escalation keyword heard; transferring", node=fm.current_node)

        async def escalate() -> None:
            await fm.set_node_from_config(await self._escalate(fm, "emergency", None))

        self._spawn(escalate())

    def is_emergency(self, text: str) -> bool:
        """Does the caller's turn name an escalation keyword? Curly apostrophes count as
        straight ones, as speech-to-text writes both."""
        lowered = text.lower().replace("\u2019", "'")
        return any(k in lowered for k in self._keywords)

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # -- caller context prefetch (D41) ------------------------------------------------------

    def start_prefetch(self, number: str) -> None:
        """Look up the calling number while the greeting plays. Never awaited by the greeting;
        never verifies anyone. Does nothing unless the deployment enables lookup_caller."""
        if "lookup_caller" not in self._enabled or self._prefetch_task is not None:
            return
        self._prefetch_task = asyncio.create_task(self._prefetch(number))

    async def _prefetch(self, number: str) -> dict[str, Any] | None:
        outcome = "error"
        started = time.perf_counter()
        with tracer().start_as_current_span("prefetch", context=self._trace_parent) as span:
            try:
                result = await asyncio.wait_for(
                    call_tool(self.client, "lookup_caller", {"phone_e164": number}),
                    PREFETCH_TIMEOUT_S,
                )
                if "error" in result:
                    return None
                outcome = "matched" if result.get("matched") else "no_match"
                return result if result.get("matched") else None
            except TimeoutError:
                outcome = "timeout"
                return None
            finally:
                span.set_attribute("prefetch.outcome", outcome)
                span.set_attribute("prefetch.ms", round((time.perf_counter() - started) * 1000, 1))
                PREFETCH.labels(self.d.customer.id, outcome).inc()
                logger.info("caller prefetch", outcome=outcome)  # never the number or the record

    def _release_prefetch(self, fm: FlowManager, verified: dict[str, Any]) -> str | None:
        """After a successful verification: the prefetched context, if it was for the same
        record (subject_ref matches) and is already here. A note for the next node, or None."""
        task = self._prefetch_task
        if task is None or not task.done() or task.cancelled() or task.exception() is not None:
            if task is not None:
                PREFETCH.labels(self.d.customer.id, "late" if not task.done() else "unused").inc()
            return None
        found = task.result()
        if not found or not verified.get("subject_ref"):
            return None
        if found.get("subject_ref") != verified["subject_ref"]:
            PREFETCH.labels(self.d.customer.id, "other_person").inc()  # a shared or spoofed phone
            return None
        PREFETCH.labels(self.d.customer.id, "used").inc()
        parts = []
        for tool, answer in (found.get("context") or {}).items():
            if tool in self._enabled and isinstance(answer, dict):
                self._absorb(tool, answer, fm)  # as if the tool had just been called
                parts.append(f"{tool}: {answer}")
        if not parts:
            return None
        return (
            "Already looked up for this verified caller (don't call these tools again for the "
            "same information): " + "; ".join(parts) + "."
        )

    def _absorb(self, tool: str, result: dict[str, Any], fm: FlowManager) -> None:
        self.evidence.record_tool(tool, result)  # looked up before the call: no call event

    def _record(self, tool: str, result: dict[str, Any]) -> None:
        """A gateway result: evidence for the guardrail (D39) and a call event (D76)."""
        self.evidence.record_tool(tool, result)
        error = result.get("error")
        self._event("tool", tool, str(error) if error else "ok")

    def _event(self, kind: str, name: str, outcome: str, reason: str | None = None) -> None:
        if self.on_event is not None:
            self.on_event(kind, name, outcome, reason)

    # -- nodes -----------------------------------------------------------------------------

    def _node(
        self, name: str, task: str, functions: list[FlowsFunctionSchema], **extra: Any
    ) -> NodeConfig:
        role = system_prompt(self.d, self._now())
        self.evidence.add_instructions(role)  # never read back to the caller (D43)
        self.evidence.add_instructions(task, task=True, source=f"task:{name}")
        node: NodeConfig = {
            "name": name,
            "role_message": role,
            "task_messages": _task(task),
            "functions": list[Any](functions),
        }
        node.update(extra)  # type: ignore[typeddict-item]
        return node

    def end(self) -> NodeConfig:
        return {
            "name": "end",
            "task_messages": _task("The call is ending."),
            "functions": [],
            "pre_actions": [{"type": "end_conversation", "text": GOODBYE}],
            "respond_immediately": False,
        }

    def transfer_node(self) -> NodeConfig:
        """No tools and no inference while the phone provider moves the call (see _escalate)."""
        return {
            "name": "transfer",
            "task_messages": _task("The caller is being transferred. Say nothing."),
            "functions": [],
            "respond_immediately": False,
        }

    def after_hours(self, emergency: bool) -> NodeConfig:
        instruction = self.d.escalation.emergency_instruction or DEFAULT_EMERGENCY
        task = "We're closed, so nobody can take the call right now. " + (
            f"This may be an emergency. {instruction}"
            if emergency
            else "Say when we next open and offer to keep helping with what you can do."
        )
        return self._node(
            "after_hours",
            task,
            [self._fn("end_call", "The caller is done.", {}, [], self._end_call)],
        )

    def no_transfer(self) -> NodeConfig:
        return self._node(
            "no_transfer",
            NO_TRANSFER,
            [self._fn("end_call", "The caller is done.", {}, [], self._end_call)],
        )

    # -- handlers --------------------------------------------------------------------------

    async def _end_call(self, _args: FlowArgs, fm: FlowManager) -> tuple[Any, NodeConfig | None]:
        if asked_to_wait(fm):
            return _result(error=NOT_THE_END), None
        return None, self.end()

    async def _escalate_handler(
        self, args: FlowArgs, fm: FlowManager
    ) -> tuple[Any, NodeConfig | None]:
        if fm.state.get("escalated"):
            return _result(status="already transferring"), None
        reason = str(args.get("reason")) if args.get("reason") in REASONS else "other"
        summary = args.get("summary")
        return None, await self._escalate(fm, reason, str(summary) if summary else None)

    async def _escalate(self, fm: FlowManager, reason: str, summary: str | None) -> NodeConfig:
        """Where escalation goes: a warm transfer, the after-hours path, or no transfer at all."""
        fm.state["escalated"] = True
        body: dict[str, Any] = {"reason": reason}
        if summary:
            body["summary"] = summary[:300]
        handoff = await call_tool(self.client, "escalate_to_human", body)  # audited at the gateway
        self._record("escalate_to_human", handoff)
        if "handoff_message" in handoff:
            fm.state["handoff_message"] = handoff["handoff_message"]
        if not is_open(self.d.business_hours, self._now()):
            self._event("transfer", "after_hours", "not_started", reason)
            return self.after_hours(emergency=reason == "emergency")
        if not (self.warm_transfer or self.transfer):
            self._event("transfer", "none", "not_started", reason)
            return self.no_transfer()
        # Started here, not as a node action: Flows waits for a node's function actions to cross
        # the pipeline, and moving the call ends the pipeline. The transfer node stops Ava talking.
        self._event("transfer", "warm" if self.warm_transfer else "cold", "started", reason)
        self._spawn(self._run_transfer(fm, self.briefing(fm, reason, summary)))
        return self.transfer_node()

    async def _run_transfer(self, fm: FlowManager, briefing: str) -> None:
        line = fm.state["handoff_message"]
        kind = "warm" if self.warm_transfer else "cold"
        try:
            with tracer().start_as_current_span(f"transfer.{kind}", context=self._trace_parent):
                if self.warm_transfer:
                    await self.warm_transfer(briefing)
                elif self.transfer:
                    await self.transfer(line)
            if kind == "cold":
                TRANSFERS.labels(self.d.customer.id, "cold", "started").inc()
        except Exception as e:
            TRANSFERS.labels(self.d.customer.id, kind, "failed").inc()
            logger.error("transfer failed", error=type(e).__name__)
            self._event("transfer", kind, "failed")
            fm.state["escalated"] = False
            await fm.set_node_from_config(self.no_transfer())

    async def _search_handler(self, args: FlowArgs, _fm: FlowManager) -> tuple[Any, None]:
        """Knowledge retrieval (D40): embed the question here, search through the gateway (scoped
        to this deployment by its token), and let the passages back what Ava says next."""
        query = " ".join(str(args.get("query") or "").split())[:300]
        if len(query) < 2:
            return _result(error="Say what to look up, in a few words."), None
        budget = self.d.latency_budget.retrieval_ms or 150
        started = time.perf_counter()
        with tracer().start_as_current_span("knowledge.retrieve") as span:
            embedder = self._embedder
            if embedder is None:  # loaded at server start (create_app), so normally instant
                embedder = self._embedder = await asyncio.to_thread(local_embedder)
            with tracer().start_as_current_span("knowledge.embed"):
                vector = await asyncio.to_thread(embedder.embed_query, query)
            embed_ms = (time.perf_counter() - started) * 1000
            body = {"query": query, "query_embedding": vector,
                    "embedding_model": embedder.model_name}  # fmt: skip
            result = await call_tool(self.client, "search_knowledge", body)
            total_ms = (time.perf_counter() - started) * 1000
            chunks = result.get("chunks") or []
            span.set_attributes(
                {
                    "knowledge.embed_ms": round(embed_ms, 2),
                    "knowledge.total_ms": round(total_ms, 2),
                    "knowledge.budget_ms": budget,
                    "knowledge.within_budget": total_ms <= budget,
                    "knowledge.chunks": len(chunks),
                    "knowledge.chunk_ids": ",".join(c["chunk_id"] for c in chunks),
                }
            )
        TURN_LATENCY.labels(self.d.customer.id, "retrieval").observe(total_ms / 1000)
        if total_ms > budget:
            logger.warning("retrieval over budget", total_ms=round(total_ms), budget_ms=budget)
        self._event("tool", "search_knowledge", str(result.get("error") or "ok"))
        if "error" in result:
            return result, None
        for c in chunks:
            self.evidence.add_knowledge(c["text"])  # approved, and retrieved in this call (D39)
        if self.on_note is not None:
            for c in chunks:  # cited on the agent turn that answers
                self.on_note("knowledge", {"chunk_id": c["chunk_id"], "score": c["score"]})
        if not chunks:
            return _result(passages=[], note="Nothing in the knowledge base answers this."), None
        passages = [{"chunk_id": c["chunk_id"], "section": c["section"], "text": c["text"]}
                    for c in chunks]  # fmt: skip
        # The closest passages come back even when none is about the question: their scores
        # don't tell a miss from a hit (D79), so the model is told, and the guardrail checks.
        return _result(passages=passages, note=ONLY_FROM_PASSAGES), None

    # -- helpers ---------------------------------------------------------------------------

    def briefing(self, fm: FlowManager, reason: str, summary: str | None) -> str:
        """What the front desk hears before taking the call: from state, redacted where possible.

        Built from what the code knows (verified or not, what they asked for) plus the LLM's
        one-line summary with names, dates of birth and numbers removed; staff ask the caller.
        Names are learned from the whole call (what the caller said, the name they verified
        with), so the summary loses them even without a cue. A name never said with a cue and
        never verified can still get through (D18); the tool tells the LLM to leave names out.
        """
        parts = [
            f"Hi, this is {self.d.agent.persona_name}, the virtual assistant.",
            f"I have a caller who {REASONS.get(reason, REASONS['other'])}.",
            "They have been verified." if fm.state.get("verified") else "They are not verified.",
        ]
        if fm.state.get("request_label"):
            parts.append(f"They want to {fm.state['request_label']}.")
        if summary:
            redacted = redactor_for(self.d).redact_call([*self._heard, summary[:300]])
            text = redacted[-1][0]
            for placeholder in PLACEHOLDERS.values():
                text = text.replace(placeholder, SPOKEN_PLACEHOLDERS.get(placeholder, "a detail"))
            parts.append(re.sub(r"\s+", " ", text).strip())
        return " ".join(parts)

    def _require_verified(self, fm: FlowManager | None) -> None:
        if fm is None or not fm.state.get("verified"):
            raise FlowGateError("this node needs a verified caller")

    async def _after_verification(
        self,
        fm: FlowManager,
        result: dict[str, Any],
        on_verified: Callable[[], NodeConfig | None],
    ) -> tuple[Any, NodeConfig | None]:
        """Shared by every verification tool: verified -> on, locked -> escalate, else retry."""
        if result.get("verified") is True:
            fm.state["verified"] = True  # the only place this is set
            return _result(verified=True), on_verified()
        locked = result.get("error") == "verification_locked" or (
            result.get("verified") is False and result.get("attempts_remaining") == 0
        )
        if locked:
            if self.d.escalation.triggers.verification_failed is False:
                message = "Can't verify on this call."
                return _result(verified=False, message=message), self.no_transfer()
            return _result(verified=False), await self._escalate(fm, "verification_failed", None)
        return result, None

    def _fn(
        self,
        name: str,
        description: str,
        properties: dict[str, Any],
        required: list[str],
        handler: Callable[..., Awaitable[Any]],
    ) -> FlowsFunctionSchema:
        return FlowsFunctionSchema(
            name=name,
            description=description,
            properties=properties,
            required=required,
            handler=handler,
        )

    def _search_schema(self) -> FlowsFunctionSchema:
        description, properties, required = llm_parameters("search_knowledge")
        return self._fn("search_knowledge", description, properties, required, self._search_handler)

    def _escalate_schema(self) -> FlowsFunctionSchema:
        description, properties, required = llm_parameters("escalate_to_human")
        return self._fn(
            "escalate_to_human", description, properties, required, self._escalate_handler
        )


class ConfigFlow(BaseFlow):
    """The graph a deployment describes in `flow:` (D26, D31). Nothing here knows any customer.

    The constraints that keep the LLM honest are config, enforced here in code:
    - offers: ids the gateway returned in this call (slots, appointments) are remembered, per list;
    - pick: a choice's arguments must be one of those ids, or the choice is refused;
    - fill: a tool's id fields are filled from picks, so the LLM never sees or sets them;
    - on_error: a tool error code can route to another node (e.g. slot taken -> offer again).
    """

    def __init__(self, d: Deployment, client: GatewayClient, **kwargs: Any) -> None:
        super().__init__(d, client, **kwargs)
        self.flow = d.flow

    def initial_state(self, fm: FlowManager) -> None:
        super().initial_state(fm)
        fm.state.update(
            offers={name: {} for name in self.flow.offers or {}},  # list -> id -> item
            picked={},  # pick argument -> id, chosen by the caller from an offers list
            noted={},  # note argument -> the LLM's latest text for it (a visit reason, D69)
            chosen={},  # offers list -> the item chosen from it (for read-backs)
            readback=None,  # {"node", "replies_before"}: the read-back said, awaiting a yes
            node_replies=0,  # caller replies before the latest node was built (day_search)
        )

    def on_node_entered(self, name: str) -> None:
        super().on_node_entered(name)
        spec = self.flow.nodes.get(name)
        # Only offered dates and times may be said here (D63); elsewhere the usual checks.
        self.evidence.offered_times_only = bool(spec and spec.offered_times_only)

    def initial_node(self) -> NodeConfig:
        return self.node(self.flow.start, None)

    def node(
        self,
        name: str,
        fm: FlowManager | None,
        note: str | None = None,
        choice: tuple[Any, Mapping[str, str]] | None = None,
        *,
        say_readback: bool = True,
    ) -> NodeConfig:
        """Build a node. `choice`: the (choice, ids) that leads here, recorded after the node's
        own choices are forgotten, so a choice back into its own node keeps its pick."""
        spec = self.flow.nodes[name]
        if spec.requires_verified:
            self._require_verified(fm)
        if fm is not None:
            self._forget_choices(name, spec, fm)
            if choice is not None:
                self._record_choice(*choice, fm)
            fm.state["node_replies"] = len(_caller_replies(fm))
        if spec.end_call:
            node = self.end()
            node["name"] = name
            return node
        functions = [self._tool(name, tool) for tool in spec.tools or []]
        functions += [self._choice(c) for c in spec.choices or []]
        extra: dict[str, Any] = {}
        if spec.speak_greeting:
            extra = {
                # The greeting with the AI disclosure and recording consent in it (D45).
                "pre_actions": [{"type": "tts_say", "text": opening(self.d)}],
                "respond_immediately": False,
            }
        elif spec.readback and fm is not None and say_readback:
            # Said from the chosen items, then wait: the caller's answer decides (confirm).
            line = render(spec.readback, fm.state["chosen"], self.d.business_hours.timezone)
            fm.state["readback"] = {"node": name, "replies_before": len(_caller_replies(fm))}
            extra = {"pre_actions": [{"type": "tts_say", "text": line}],
                     "respond_immediately": False}  # fmt: skip
        task = f"{note.strip()} {spec.task}" if note else spec.task
        return self._node(name, task, functions, **extra)

    def _forget_choices(self, name: str, spec: FlowNode, fm: FlowManager) -> None:
        """Entering a node undoes what its choices would set: the caller is choosing again. A
        choice back into the same node (another offered time during a read-back) is a change
        of what was chosen, not a new choice, so entering keeps it."""
        for choice in spec.choices or []:
            if choice.to == name:
                continue
            for arg, offer in (choice.pick or {}).items():
                fm.state["picked"].pop(arg, None)
                fm.state["chosen"].pop(offer, None)
            if choice.label:
                fm.state["request_label"] = None

    def _absorb(self, tool: str, result: dict[str, Any], fm: FlowManager) -> None:
        super()._absorb(tool, result, fm)
        self._remember(tool, result, fm)

    def _remember(self, tool: str, result: dict[str, Any], fm: FlowManager) -> None:
        for name, offer in (self.flow.offers or {}).items():
            for source in offer.from_:
                items = result.get(source.field) if source.tool == tool else None
                if not isinstance(items, list):
                    continue
                known = fm.state["offers"].setdefault(name, {})
                if source.replace:
                    known.clear()
                for item in items:
                    if isinstance(item, dict) and item.get(offer.id):
                        known[str(item[offer.id])] = item
                        if offer.when and item.get(offer.when):
                            self.evidence.add_offered_time(str(item[offer.when]))

    def _tool(self, node_name: str, tool: str) -> FlowsFunctionSchema:
        spec = self.flow.nodes[node_name]
        entry = catalog()[tool]
        fills = (spec.fill or {}).get(tool, {})
        noted = (spec.noted or {}).get(tool, {})
        names = name_fields(tool)
        description, properties, required = llm_parameters(tool)
        properties = {k: v for k, v in properties.items() if k not in fills}
        required = [r for r in required if r not in fills]

        async def handle(args: FlowArgs, fm: FlowManager) -> tuple[Any, NodeConfig | None]:
            if entry.get("requires_verified_caller") and not fm.state.get("verified"):
                return _result(error="Verify the caller first."), None  # also refused upstream
            if tool in (spec.confirm or []):
                refusal = self._unconfirmed(node_name, fm)
                if refusal:
                    logger.info("tool refused: not confirmed", tool=tool, node=node_name)
                    return _result(error=refusal), None
            body = {k: v for k, v in args.items() if k not in fills}
            if entry.get("verifies"):
                heard = self._heard + _caller_replies(fm)
                as_heard = dict(body)
                for field in names:  # the caller's spelling beats what the LLM heard
                    if isinstance(body.get(field), str):
                        spelled = prefer_spelling(body[field], heard)
                        if spelled != body[field]:
                            logger.info("name taken from the caller's spelling", field=field)
                            body[field] = spelled
                # Spelled letters get misheard too ("t e s d w e l l", found live): once the
                # spelling has failed with these details, the next try is the name as heard.
                if _key(tool, body) in self._failed and _key(tool, as_heard) not in self._failed:
                    logger.info("the spelling didn't verify; trying the name as heard")
                    body = as_heard
            for field, pick in fills.items():
                if pick not in fm.state["picked"]:
                    return _result(error=f"Nothing has been chosen for {field} yet."), None
                body[field] = fm.state["picked"][pick]
            for field, note in noted.items():  # optional: the LLM's own value wins (D69)
                if not body.get(field) and (text := fm.state.get("noted", {}).get(note)):
                    body[field] = text
            for field in names:  # a cue the briefing's redactor learns the name from
                if body.get(field):
                    self._heard.append(f"My name is {body[field]}.")
            if entry["changes_records"] and self.d.rollout_mode == "assisted":
                # The write waits for an operator (D46): tell the caller why it's quiet.
                await fm.worker.queue_frame(TTSSpeakFrame(HOLD_LINE, append_to_context=False))
                if self.on_spoken is not None:
                    self.on_spoken(HOLD_LINE, "hold")
            result = await call_tool(self.client, tool, body)
            if entry.get("verifies") and result.get("verified") is False:
                self._failed.add(_key(tool, body))
            self._record(tool, result)
            self._remember(tool, result, fm)
            if entry.get("verifies"):
                target, verified = spec.on_verified, result

                def verified_node() -> NodeConfig | None:
                    note = self._release_prefetch(fm, verified)  # only now, only if it's them
                    return self.node(target, fm, note) if target else None

                result = {k: v for k, v in result.items() if k != "subject_ref"}  # not the LLM's
                return await self._after_verification(fm, result, verified_node)
            if "error" in result:
                route = (spec.on_error or {}).get(result["error"])
                if route is not None:
                    return result, self.node(route.to, fm, route.note)
                return result, None  # stay: the LLM explains, retries or offers a transfer
            target = (spec.next or {}).get(tool)
            return result, self.node(target, fm) if target else None

        return self._fn(tool, description, properties, required, handle)

    def _choice(self, choice: Any) -> FlowsFunctionSchema:
        picks: dict[str, str] = choice.pick or {}
        properties: dict[str, dict[str, Any]] = {
            arg: {"type": "string", "description": f"One of the {offer} offered in this call: "
                  f"its {self._offer(offer).id}, exactly as given."}
            for arg, offer in picks.items()
        }  # fmt: skip
        notes: dict[str, str] = choice.notes or {}
        # Optional, so null is allowed: gpt-oss sends "visit_reason": null for "not said", and
        # Groq refused the whole call over it (live, 2026-12-09; D77).
        properties |= {arg: {"type": ["string", "null"], "maxLength": NOTE_CHARS,
                             "description": what}
                       for arg, what in notes.items()}  # fmt: skip

        async def handle(args: FlowArgs, fm: FlowManager) -> tuple[Any, NodeConfig | None]:
            for arg in notes:  # kept for the call; never logged (it can be health information)
                text = args.get(arg)
                if isinstance(text, str) and text.strip():
                    fm.state.setdefault("noted", {})[arg] = text.strip()[:NOTE_CHARS]
            for arg, offer in picks.items():
                if str(args.get(arg)) not in fm.state["offers"].get(offer, {}):
                    # The LLM can only choose what the gateway offered in this call.
                    message = f"Only one of the {offer} offered in this call can be chosen."
                    return _result(error=message), None
            if self.flow.nodes[choice.to].end_call and asked_to_wait(fm):
                return _result(error=NOT_THE_END), None
            ids = {a: str(args[a]) for a in picks}
            # The caller named a day in the reply that led here ("Tuesday, please"): search for
            # it now, in code, rather than the model asking for a more exact time first (D63).
            reply = _replies_here(fm)
            if reply and self.flow.nodes[choice.to].day_search:
                self._record_choice(choice, ids, fm)
                found = await self._search_day(choice.to, fm, reply)
                if found is not None:
                    return None, found
            return None, self._apply_choice(choice, ids, fm)

        return self._fn(choice.name, choice.description, properties, list(picks), handle)

    def _apply_choice(self, choice: Any, ids: Mapping[str, str], fm: FlowManager) -> NodeConfig:
        """Record what was chosen ({argument: offered id}) and build the choice's next node."""
        return self.node(choice.to, fm, choice=(choice, ids))

    def _record_choice(self, choice: Any, ids: Mapping[str, str], fm: FlowManager) -> None:
        for arg, offer in (choice.pick or {}).items():
            fm.state["picked"][arg] = ids[arg]
            fm.state["chosen"][offer] = fm.state["offers"][offer][ids[arg]]
        if choice.label:
            fm.state["request_label"] = choice.label

    async def shortcut(self, fm: FlowManager, reply: str) -> NodeConfig | None:
        """What the caller's reply settles in code, before the LLM runs (ChoiceShortcut): an
        offered time it names (D60), else the day it names, searched now (D63), even before the
        model took the booking choice (D66). None: the LLM goes on as usual."""
        chosen = self.named_choice(fm, reply)
        if chosen is not None:
            return chosen
        name = str(fm.current_node or "")
        if name in self.flow.nodes and self.flow.nodes[name].day_search:
            return await self._search_day(name, fm, reply)
        confirmed_here = await self._confirm_on_yes(name, fm, reply)
        if confirmed_here is not None:
            return confirmed_here
        return await self._book_on_named_day(name, fm, reply)

    async def _confirm_on_yes(self, name: str, fm: FlowManager, reply: str) -> NodeConfig | None:
        """A short, clear yes to the read-back runs the node's `confirm` tool in code (D67): live,
        gpt-oss answered "Yeah." with "You're booked" and no tool call. Only when the node has
        one confirm tool, every field it needs comes from the node's `fill` (an optional one,
        like a visit reason, is left out), and the reply is a few words, not a question."""
        spec = self.flow.nodes.get(name)
        if spec is None or len(spec.confirm or []) != 1 or not spec.readback:
            return None
        (tool,) = spec.confirm or []
        _, _, required = llm_parameters(tool)
        fills = (spec.fill or {}).get(tool, {})
        why = (
            "fields" if any(f not in fills for f in required)
            else "not_only_yes" if not only_yes(reply)
            else "unconfirmed" if self._unconfirmed(name, fm) is not None
            else None
        )  # fmt: skip
        if why is not None:
            # Why the LLM gets this reply instead (D77): reason codes only, never the words.
            logger.info("read-back reply left to the LLM", node=name, why=why,
                        words=len(reply.split()))  # fmt: skip
            return None
        logger.info("confirmed from the caller's yes", tool=tool, node=name)
        handler: Any = self._tool(name, tool).handler  # (args, fm), as the LLM's call runs it
        result, after = await handler({}, fm)
        # The model didn't make this call, so the next node's note carries its result.
        said = f"The caller said yes, and the system called {tool}: {result}."
        if "error" in result:
            route = (spec.on_error or {}).get(str(result["error"]))
            if route is not None:
                return self.node(route.to, fm, f"{said} {route.note or ''}")
            # No route: the LLM explains it here, without the read-back said again.
            note = f"{said} Tell the caller it didn't go through, and offer the front desk."
            return self.node(name, fm, note, say_readback=False)
        target = (spec.next or {}).get(tool)
        return self.node(target, fm, said) if target else after

    async def _book_on_named_day(self, name: str, fm: FlowManager, reply: str) -> NodeConfig | None:
        """A day named before the model took the node's booking choice ("I need to book a
        visit." ... "Tuesday, please." while still in `request`): the choice is made and the
        day searched in code (D66). Only for the node's one pick-free choice into a
        `day_search` node, when the caller asked to book and never to cancel or move one, and
        before anything was picked: in a read-back, "Yes, Tuesday works" is a yes, not a search."""
        spec = self.flow.nodes.get(name)
        if fm.state["picked"]:
            return None
        choices = (spec.choices or []) if spec else []
        booking = [c for c in choices if not c.pick and self.flow.nodes[c.to].day_search]
        if len(booking) != 1 or not wants_new_booking(_caller_replies(fm)):
            return None
        (choice,) = booking
        tz = self.d.business_hours.timezone
        if named_day(reply, self._now().astimezone(ZoneInfo(tz)).date()) is None:
            return None
        logger.info("choice made from the caller's words", choice=choice.name)
        self._record_choice(choice, {}, fm)
        found = await self._search_day(choice.to, fm, reply)
        return found if found is not None else self._apply_choice(choice, {}, fm)

    async def _search_day(self, name: str, fm: FlowManager, reply: str) -> NodeConfig | None:
        """The node's `day_search` for the day the caller named (D63): the found times join the
        offers list; one the reply also names is chosen (by_time, so straight to the read-back);
        otherwise the node is entered with the runtime saying the first few. None if the reply
        names no day or the search failed (the LLM handles it, and can search itself)."""
        spec = self.flow.nodes[name]
        search = spec.day_search
        tz = self.d.business_hours.timezone
        asked = named_day(reply, self._now().astimezone(ZoneInfo(tz)).date())
        if search is None or asked is None:
            return None
        day, part = asked
        body = search_body(search.args, day, day, part)
        logger.info("searching the day the caller named", node=name, part_of_day=part)
        result = await call_tool(self.client, search.tool, body)
        self._record(search.tool, result)
        self._remember(search.tool, result, fm)
        if "error" in result:
            return None
        self.evidence.add_searched_day(day)
        offer = self._offer(search.offers)
        when = offer.when or ""
        found: dict[str, Any] = {}
        for source in offer.from_:
            items = result.get(source.field) if source.tool == search.tool else None
            for item in items if isinstance(items, list) else []:
                if isinstance(item, dict) and item.get(offer.id) and item.get(when):
                    found[str(item[offer.id])] = item
        for choice in spec.choices or []:  # "Tuesday at ten": choose it, then the read-back
            if choice.by_time and list((choice.pick or {}).values()) == [search.offers]:
                ((arg, _offers),) = (choice.pick or {}).items()
                item_id = match_time(reply, found, choice.by_time, tz)
                if item_id is not None:
                    logger.info("choice made from the caller's words", choice=choice.name)
                    return self._apply_choice(choice, {arg: item_id}, fm)
        what = spoken_day(day) + (f" ({part})" if part else "")
        if not found:
            nearest = await self._nearest_days(name, fm, day, part)
            if nearest is not None:
                return nearest
            note = (f"{search.tool} found nothing open on {what}. Tell the caller, and ask "
                    "which other day would suit them.")  # fmt: skip
            return self.node(name, fm, note)
        ordered = sorted(found.values(), key=lambda item: str(item[when]))
        said = ordered[: search.max_offered or 3]
        line = offer_line(said, when, tz)
        listed = [{offer.id: item[offer.id], when: item[when]} for item in ordered]
        note = (f"The system searched {what} and just offered the caller the first "
                f"{len(said)} of these {search.offers} (don't repeat them unless asked): "
                f"{listed}. Wait for the caller to choose.")  # fmt: skip
        node = self.node(name, fm, note)
        node["pre_actions"] = [{"type": "tts_say", "text": line}]
        node["respond_immediately"] = False
        return node

    async def _nearest_days(
        self, name: str, fm: FlowManager, day: date, part: str | None
    ) -> NodeConfig | None:
        """Nothing open on the day the caller named (D74): one search of the node's
        `nearest_days` either side of it (from today on), and the runtime says the nearest days
        that have openings, so the call doesn't stall on "which other day?". The times found
        join the offers list ("Tuesday at ten" then chooses in code). None when not configured,
        the search failed or nothing is open in the range: the LLM tells the caller."""
        search = self.flow.nodes[name].day_search
        if search is None or not search.nearest_days:
            return None
        tz = ZoneInfo(self.d.business_hours.timezone)
        today = self._now().astimezone(tz).date()
        span = timedelta(days=search.nearest_days)
        start, end = max(today, day - span), day + span
        logger.info("nothing open that day; searching the nearest days", node=name)
        result = await call_tool(
            self.client, search.tool, search_body(search.args, start, end, part)
        )
        self._record(search.tool, result)
        if "error" in result:
            return None
        self._remember(search.tool, result, fm)
        offer = self._offer(search.offers)
        when = offer.when or ""
        days: set[date] = set()
        for source in offer.from_:
            items = result.get(source.field) if source.tool == search.tool else None
            for item in items if isinstance(items, list) else []:
                if isinstance(item, dict) and item.get(offer.id) and item.get(when):
                    days.add(datetime.fromisoformat(str(item[when])).astimezone(tz).date())
        days.discard(day)
        if not days:
            return None
        nearest = sorted(sorted(days, key=lambda d: (abs((d - day).days), d))[:NEAREST_SAID])
        for found in nearest:
            self.evidence.add_searched_day(found)
        listed = ", ".join(spoken_day(d) for d in nearest)
        note = (f"Nothing was open on {spoken_day(day)}{f' ({part})' if part else ''}. The "
                f"system searched the days around it and just told the caller the nearest days "
                f"with openings: {listed}. Wait for the caller to pick a day.")  # fmt: skip
        node = self.node(name, fm, note)
        node["pre_actions"] = [{"type": "tts_say", "text": nearest_line(day, part, nearest)}]
        node["respond_immediately"] = False
        return node

    def named_choice(self, fm: FlowManager, reply: str) -> NodeConfig | None:
        """The current node's `by_time` choice, made in code when the caller's reply names a
        time that fits exactly one offered item (D60): the model can't skip the choice and
        read a slot back itself, or call it booked. None when nothing fits (the LLM goes on)."""
        spec = self.flow.nodes.get(str(fm.current_node or ""))
        for choice in (spec.choices or []) if spec else []:
            if not choice.by_time or len(choice.pick or {}) != 1:
                continue
            ((arg, offer),) = (choice.pick or {}).items()
            items = fm.state["offers"].get(offer) or {}
            item_id = match_time(reply, items, choice.by_time, self.d.business_hours.timezone)
            if item_id is not None and item_id == fm.state["picked"].get(arg):
                continue  # "Yes, eleven" to the eleven o'clock's read-back: the LLM books it
            if item_id is not None:
                logger.info("choice made from the caller's words", choice=choice.name)
                return self._apply_choice(choice, {arg: item_id}, fm)
        return None

    def _offer(self, name: str) -> FlowOffer:
        return (self.flow.offers or {})[name]

    def _unconfirmed(self, node_name: str, fm: FlowManager) -> str | None:
        """Why a `confirm` tool can't run yet, or None: the read-back must have been said in
        this node, and the caller's latest reply since must be a clear yes."""
        said = fm.state.get("readback")
        if not said or said["node"] != node_name:
            return "Nothing has been read back to the caller yet."
        replies = _caller_replies(fm)[said["replies_before"] :]
        if not replies:
            return "Wait for the caller to answer the read-back."
        if not confirmed(replies[-1]):
            return ("The caller hasn't clearly said yes to the read-back. Ask them to confirm, "
                    "or use another choice if they want something different.")  # fmt: skip
        return None


def _key(tool: str, body: Mapping[str, Any]) -> tuple[str, str]:
    """A verification attempt's details, to know whether this exact try already failed."""
    return tool, repr(sorted((k, str(v).lower()) for k, v in body.items()))


NEAREST_SAID = 2  # how many of the nearest open days the runtime says (D74)


def search_body(
    args: Mapping[str, str], start: date, end: date, part: str | None
) -> dict[str, str]:
    """A day_search request (D63): `day` and `day_from` take the start, `day_to` the end (the
    same day, except in the nearest-days search, D74), and `part_of_day` the part named."""
    values = {"day": start.isoformat(), "day_from": start.isoformat(),
              "day_to": end.isoformat(), "part_of_day": part}  # fmt: skip
    return {field: str(values[source]) for field, source in args.items() if values.get(source)}


_BOOK = re.compile(r"\b(book|booking|new appointment|make an appointment|schedule (a|an|me)\b)")
_NOT_NEW = re.compile(r"\b(cancel\w*|reschedul\w*|move|change|postpone)\b")


def wants_new_booking(replies: list[str]) -> bool:
    """The caller asked to book, and never to cancel, move or change an appointment."""
    said = " ".join(replies).lower()
    return bool(_BOOK.search(said)) and not _NOT_NEW.search(said)


def _replies_here(fm: FlowManager) -> str | None:
    """The caller's latest reply, if it came after the current node was entered."""
    replies = _caller_replies(fm)
    return replies[-1] if len(replies) > fm.state.get("node_replies", len(replies)) else None


def asked_to_wait(fm: FlowManager) -> bool:
    """The caller's newest words asked Ava to stop or wait, with no goodbye ("Stop. Wait.",
    "Actually, stop, I need to think"): the call never ends on them (D78), whatever the model
    makes of them."""
    replies = _caller_replies(fm)
    if not replies or not asks_to_wait(replies[-1]):
        return False
    logger.info("end_call refused: the caller asked Ava to wait")
    return True


def _caller_replies(fm: FlowManager) -> list[str]:
    """The caller's messages in the conversation so far, in order (what the LLM was told)."""
    out = []
    for message in fm.get_current_context():
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
        if content:
            out.append(str(content))
    return out


def flow_for(
    d: Deployment,
    client: GatewayClient,
    *,
    transfer: Transfer | None = None,
    warm_transfer: WarmTransfer | None = None,
    now: Callable[[], datetime] | None = None,
    embedder: Embedder | None = None,
) -> BaseFlow:
    """The deployment's graph. Every deployment describes its own; there is no built-in one.
    embedder: for search_knowledge (default: the local model, loaded once per process)."""
    return ConfigFlow(
        d, client, transfer=transfer, warm_transfer=warm_transfer, now=now, embedder=embedder
    )
