"""The call as a conversation graph (Pipecat Flows), built from deployment.yaml.

Two graphs share one base (BaseFlow: escalation, transfers, briefing, keyword escalation, the
verification gate):
- ConfigFlow: the graph a deployment describes in its `flow:` section (D26). Any customer.
- CallFlow: the built-in appointment-scheduling graph, for deployments without `flow:`:

    greet -> verify -> request -> offer_slots -> confirm -> wrap_up -> end
                                \\-> confirm (cancel)

In both: any node -> escalate_to_human -> transfer | after_hours | no_transfer, and any caller
turn naming an escalation keyword -> transfer (emergency), in code.

Each node exposes only the tools it needs. The rules that matter are in code, matching the
gateway (D23), not only in prompts:
- Nodes that need a verified caller can only be built once this call's state says so
  (`_require_verified` raises otherwise), and only a verification tool's handler sets that.
- CallFlow: reschedule/cancel act only on an appointment the gateway listed for this caller; a
  booking only on a slot the gateway offered in this call; booking tools take no ids from the
  LLM at all (the handler fills them from state).
"""

import asyncio
import re
from collections.abc import Awaitable, Callable, Coroutine
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from loguru import logger
from opentelemetry import context as otel_context
from opentelemetry.trace import Span
from pipecat.flows import FlowArgs, FlowManager, FlowsFunctionSchema, NodeConfig

from voice_runtime.config import Deployment
from voice_runtime.gateway import GatewayClient, catalog
from voice_runtime.hours import is_open
from voice_runtime.observability import TRANSFERS
from voice_runtime.pipeline import system_prompt
from voice_runtime.redaction import PLACEHOLDERS, redactor_for
from voice_runtime.tools import call_tool, llm_parameters
from voice_runtime.tracing import tracer

Transfer = Callable[[str], Awaitable[None]]  # cold: say this line, then dial the front desk
WarmTransfer = Callable[[str], Awaitable[None]]  # warm: brief the front desk with this summary
Request = Literal["book", "reschedule", "cancel"]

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
    ) -> None:
        self.d, self.client = d, client
        self.transfer, self.warm_transfer = transfer, warm_transfer
        self._now = now or (lambda: datetime.now(ZoneInfo(d.business_hours.timezone)))
        self._keywords = [k.lower() for k in d.escalation.triggers.keywords or []]
        self._enabled = set(d.tools.enabled)
        # What the caller said, kept only so the briefing's redaction can learn their name.
        self._heard: list[str] = []
        # Work that must not run inside the pipeline (see on_caller_turn and _escalate).
        self._tasks: set[asyncio.Task[None]] = set()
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
        if self._node_span is not None:
            self._node_span.end()
            self._node_span = None

    # -- set-up ----------------------------------------------------------------------------

    def global_functions(self) -> list[FlowsFunctionSchema]:
        return [self._escalate_schema()] if "escalate_to_human" in self._enabled else []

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
        lowered = text.lower()
        if fm.state.get("escalated") or not any(k in lowered for k in self._keywords):
            return
        fm.state["escalated"] = True
        logger.warning("escalation keyword heard; transferring", node=fm.current_node)

        async def escalate() -> None:
            await fm.set_node_from_config(await self._escalate(fm, "emergency", None))

        self._spawn(escalate())

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # -- nodes -----------------------------------------------------------------------------

    def _node(
        self, name: str, task: str, functions: list[FlowsFunctionSchema], **extra: Any
    ) -> NodeConfig:
        node: NodeConfig = {
            "name": name,
            "role_message": system_prompt(self.d, self._now()),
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

    async def _end_call(self, _args: FlowArgs, _fm: FlowManager) -> tuple[Any, NodeConfig]:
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
        if "handoff_message" in handoff:
            fm.state["handoff_message"] = handoff["handoff_message"]
        if not is_open(self.d.business_hours, self._now()):
            return self.after_hours(emergency=reason == "emergency")
        if not (self.warm_transfer or self.transfer):
            return self.no_transfer()
        # Started here, not as a node action: Flows waits for a node's function actions to cross
        # the pipeline, and moving the call ends the pipeline. The transfer node stops Ava talking.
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
            fm.state["escalated"] = False
            await fm.set_node_from_config(self.no_transfer())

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

    def _gateway_fn(self, tool: str, handler: Callable[..., Awaitable[Any]]) -> FlowsFunctionSchema:
        description, properties, required = llm_parameters(tool)
        return self._fn(tool, description, properties, required, handler)

    def _escalate_schema(self) -> FlowsFunctionSchema:
        description, properties, required = llm_parameters("escalate_to_human")
        return self._fn(
            "escalate_to_human", description, properties, required, self._escalate_handler
        )


class CallFlow(BaseFlow):
    """The built-in appointment-scheduling graph (used when a deployment has no `flow:`)."""

    def initial_state(self, fm: FlowManager) -> None:
        super().initial_state(fm)
        fm.state.update(
            request=None,
            appointments={},  # appointment_id -> appointment, as the gateway listed them
            offered={},  # slot_id -> slot, as the gateway offered them in this call
            chosen_slot=None,
            appointment_id=None,
        )

    def initial_node(self) -> NodeConfig:
        return self.greet()

    def greet(self) -> NodeConfig:
        return self._node(
            "greet",
            "You've greeted the caller. Answer questions about the clinic from the facts you "
            "have. As soon as they want to book, reschedule or cancel an appointment, or ask "
            "about their own appointments, call start_verification.",
            [self._fn("start_verification", "The caller wants something that touches their "
                      "appointments; identity must be checked first.", {}, [], self._start_verification)],
            pre_actions=[{"type": "tts_say", "text": self.d.agent.greeting}],
            respond_immediately=False,
        )  # fmt: skip

    def verify(self) -> NodeConfig:
        return self._node(
            "verify",
            "Ask for the caller's full name (spelled letter by letter) and date of birth, read "
            "them back, then call verify_caller. If it fails, ask them to check and try again.",
            [self._gateway_fn("verify_caller", self._verify_caller)],
        )

    def request(self, fm: FlowManager) -> NodeConfig:
        self._require_verified(fm)
        fns = []
        if "find_patient_appointments" in self._enabled:
            fns.append(self._gateway_fn("find_patient_appointments", self._find_appointments))
        actions = [a for a, t in (("book", "book_appointment"), ("reschedule",
                   "reschedule_appointment"), ("cancel", "cancel_appointment")) if t in self._enabled]  # fmt: skip
        fns.append(
            self._fn(
                "choose_request",
                "Record what the caller wants. For reschedule or cancel, first look up their "
                "appointments and pass the appointment_id of the one they mean.",
                {
                    "action": {"type": "string", "enum": actions},
                    "appointment_id": {"type": "string", "description": "From find_patient_appointments."},
                },
                ["action"],
                self._choose_request,
            )
        )  # fmt: skip
        return self._node(
            "request",
            "The caller is verified. Find out whether they want to book a new appointment, "
            "reschedule one or cancel one. Never read out ids.",
            fns,
        )

    def offer_slots(self, fm: FlowManager, note: str = "") -> NodeConfig:
        self._require_verified(fm)
        return self._node(
            "offer_slots",
            f"{note}Ask when they'd like to come in, call search_open_slots, and offer two or "
            "three of the times it returns. When they pick one, call choose_slot with its "
            "slot_id. Only offer times the tool returned.",
            [
                self._gateway_fn("search_open_slots", self._search_slots),
                self._fn(
                    "choose_slot",
                    "The caller picked one of the offered times.",
                    {"slot_id": {"type": "string", "description": "From search_open_slots."}},
                    ["slot_id"],
                    self._choose_slot,
                ),
            ],
        )

    def confirm(self, fm: FlowManager) -> NodeConfig:
        self._require_verified(fm)
        request: Request = fm.state["request"]
        tool = f"{request}_appointment"
        what = {
            "book": "the appointment time and, if they gave one, the reason",
            "reschedule": "the old and the new appointment times",
            "cancel": "the appointment they want to cancel",
        }[request]
        params: dict[str, Any] = (
            {
                "reason": {
                    "type": "string",
                    "maxLength": 200,
                    "description": "Visit reason, if given.",
                }
            }
            if request == "book"
            else {}
        )
        return self._node(
            "confirm",
            f"Read back {what} and ask the caller to confirm. Only after a clear yes, call "
            f"{tool}. If they want a different time call pick_other_time; if they want "
            "something else entirely call change_request.",
            [
                self._fn(tool, "Do it: the caller said yes to the read-back.", params, [],
                         self._commit),
                self._fn("pick_other_time", "The caller wants a different time.", {}, [],
                         self._pick_other_time),
                self._fn("change_request", "The caller wants to do something else.", {}, [],
                         self._change_request),
            ],
        )  # fmt: skip

    def wrap_up(self, fm: FlowManager) -> NodeConfig:
        self._require_verified(fm)
        return self._node(
            "wrap_up",
            "Tell the caller it's done, in one sentence with the day and time. Ask if there's "
            "anything else. If yes, call another_request; if not, call end_call.",
            [
                self._fn("another_request", "The caller wants something else.", {}, [],
                         self._change_request),
                self._fn("end_call", "The caller is done.", {}, [], self._end_call),
            ],
        )  # fmt: skip

    async def _start_verification(self, _args: FlowArgs, fm: FlowManager) -> tuple[Any, NodeConfig]:
        if fm.state.get("verified"):
            return None, self.request(fm)
        return None, self.verify()

    async def _verify_caller(
        self, args: FlowArgs, fm: FlowManager
    ) -> tuple[Any, NodeConfig | None]:
        if args.get("full_name"):
            self._heard.append(f"My name is {args['full_name']}.")  # a cue the redactor learns from
        result = await call_tool(self.client, "verify_caller", dict(args))
        return await self._after_verification(fm, result, lambda: self.request(fm))

    async def _find_appointments(self, args: FlowArgs, fm: FlowManager) -> tuple[Any, None]:
        result = await call_tool(self.client, "find_patient_appointments", dict(args))
        for a in result.get("appointments", []):
            fm.state["appointments"][a["appointment_id"]] = a
        return result, None

    async def _choose_request(
        self, args: FlowArgs, fm: FlowManager
    ) -> tuple[Any, NodeConfig | None]:
        action = args.get("action")
        if action not in ("book", "reschedule", "cancel"):
            return _result(error="Unknown action."), None
        appointment_id = args.get("appointment_id")
        if action != "book":
            if appointment_id not in fm.state["appointments"]:
                # The LLM can only act on an appointment the gateway listed for this caller.
                return _result(
                    error="Look up the caller's appointments first and use one of those ids."
                ), None
            fm.state["appointment_id"] = appointment_id
        fm.state["request"] = action
        fm.state["request_label"] = f"{action} an appointment"
        if action == "cancel":
            return None, self.confirm(fm)
        return None, self.offer_slots(fm)

    async def _search_slots(self, args: FlowArgs, fm: FlowManager) -> tuple[Any, None]:
        result = await call_tool(self.client, "search_open_slots", dict(args))
        for s in result.get("slots", []):
            fm.state["offered"][s["slot_id"]] = s
        return result, None

    async def _choose_slot(self, args: FlowArgs, fm: FlowManager) -> tuple[Any, NodeConfig | None]:
        slot_id = args.get("slot_id")
        if slot_id not in fm.state["offered"]:
            return _result(error="Only a slot_id from search_open_slots can be chosen."), None
        fm.state["chosen_slot"] = slot_id
        return None, self.confirm(fm)

    async def _commit(self, args: FlowArgs, fm: FlowManager) -> tuple[Any, NodeConfig | None]:
        self._require_verified(fm)
        request: Request = fm.state["request"]
        body: dict[str, Any]
        if request == "book":
            body = {"slot_id": fm.state["chosen_slot"]}
            if args.get("reason"):
                body["reason"] = args["reason"]
        elif request == "reschedule":
            body = {
                "appointment_id": fm.state["appointment_id"],
                "new_slot_id": fm.state["chosen_slot"],
            }
        else:
            body = {"appointment_id": fm.state["appointment_id"]}
        tool = f"{request}_appointment"
        result = await call_tool(self.client, tool, body)
        if "error" not in result:
            return result, self.wrap_up(fm)
        if result["error"] == "slot_unavailable":
            fm.state["offered"] = {a["slot_id"]: a for a in result.get("alternatives", [])}
            fm.state["chosen_slot"] = None
            note = (
                "That time was just taken. Apologize and offer the alternatives from the last "
                "tool result (call search_open_slots if there are none). "
            )
            return result, self.offer_slots(fm, note)
        if result["error"] in ("outside_business_hours", "slot_in_past"):
            fm.state["chosen_slot"] = None
            return result, self.offer_slots(fm, "That time can't be booked. ")
        return result, None  # unavailable etc.: stay; the LLM can retry or offer a transfer

    async def _pick_other_time(self, _args: FlowArgs, fm: FlowManager) -> tuple[Any, NodeConfig]:
        fm.state["chosen_slot"] = None
        if fm.state["request"] == "cancel":
            return None, self.request(fm)
        return None, self.offer_slots(fm)

    async def _change_request(self, _args: FlowArgs, fm: FlowManager) -> tuple[Any, NodeConfig]:
        fm.state.update(request=None, request_label=None, chosen_slot=None, appointment_id=None)
        return None, self.request(fm)


class ConfigFlow(BaseFlow):
    """The graph a deployment describes in `flow:` (D26). Nothing here knows any customer."""

    def initial_node(self) -> NodeConfig:
        assert self.d.flow is not None
        return self.node(self.d.flow.start, None)

    def node(self, name: str, fm: FlowManager | None) -> NodeConfig:
        assert self.d.flow is not None
        spec = self.d.flow.nodes[name]
        if spec.requires_verified:
            self._require_verified(fm)
        if spec.end_call:
            node = self.end()
            node["name"] = name
            return node
        functions = [self._tool(name, tool) for tool in spec.tools or []]
        functions += [self._choice(c) for c in spec.choices or []]
        extra: dict[str, Any] = {}
        if spec.speak_greeting:
            extra = {
                "pre_actions": [{"type": "tts_say", "text": self.d.agent.greeting}],
                "respond_immediately": False,
            }
        return self._node(name, spec.task, functions, **extra)

    def _tool(self, node_name: str, tool: str) -> FlowsFunctionSchema:
        assert self.d.flow is not None
        spec = self.d.flow.nodes[node_name]
        verifies = bool(catalog()[tool].get("verifies"))

        async def handle(args: FlowArgs, fm: FlowManager) -> tuple[Any, NodeConfig | None]:
            result = await call_tool(self.client, tool, dict(args))
            if verifies:
                target = spec.on_verified
                return await self._after_verification(
                    fm, result, lambda: self.node(target, fm) if target else None
                )
            if "error" in result:
                return result, None  # stay: the LLM explains, retries or offers a transfer
            target = (spec.next or {}).get(tool)
            return result, self.node(target, fm) if target else None

        return self._gateway_fn(tool, handle)

    def _choice(self, choice: Any) -> FlowsFunctionSchema:
        async def handle(_args: FlowArgs, fm: FlowManager) -> tuple[Any, NodeConfig]:
            if choice.label:
                fm.state["request_label"] = choice.label
            return None, self.node(choice.to, fm)

        return self._fn(choice.name, choice.description, {}, [], handle)


def flow_for(
    d: Deployment,
    client: GatewayClient,
    *,
    transfer: Transfer | None = None,
    warm_transfer: WarmTransfer | None = None,
    now: Callable[[], datetime] | None = None,
) -> BaseFlow:
    """The deployment's own graph if it has one, else the built-in scheduling graph."""
    cls: type[BaseFlow] = ConfigFlow if d.flow is not None else CallFlow
    return cls(d, client, transfer=transfer, warm_transfer=warm_transfer, now=now)
