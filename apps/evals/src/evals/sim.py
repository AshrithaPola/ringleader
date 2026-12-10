"""Run one scenario through the real pipeline and conversation graph (D29).

Real: build_worker, the Flows graph (flow_for), the gateway client and its contract models,
redaction, logging. Simulated: the caller (sim lines injected as caller turns), STT/TTS
(pass-through fakes), the gateway (SimGateway, which enforces verification like the real one),
transfers (recorded), and, in `fake` mode, the LLM (ScriptedAgent follows the scenario's
script). `live` mode (evals.live, D33) puts the real LLM, STT and TTS in, with a synthesized
caller; the setup below (`flow_and_client`, `record_logs`) is shared by both.
"""

import asyncio
import json
import re
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
from loguru import logger
from pipecat.flows import FlowManager
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    EagerTranscriptionFrame,
    Frame,
    FunctionCallFromLLM,
    InterimTranscriptionFrame,
    InterruptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMMessagesAppendFrame,
    LLMTextFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    UserTurnResponseCancelFrame,
)
from pipecat.processors.aggregators.llm_response_universal import (
    LLMUserAggregator,
    UserTurnStoppedMessage,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.llm_service import LLMService
from pipecat.transports.base_transport import BaseTransport
from pipecat.utils.time import time_now_iso8601
from pipecat.workers.runner import WorkerRunner

from evals.scenario import Scenario
from voice_runtime.flows import flow_for
from voice_runtime.gateway import GatewayClient, GatewaySettings, catalog
from voice_runtime.knowledge import HashEmbedder, load_docs, rank
from voice_runtime.observability import log_line
from voice_runtime.pipeline import build_worker
from voice_runtime.transcripts import Transcript

SETTLE_S = 0.25
# After a `hear` step: Pipecat ends a turn 0.5 s after its final transcript (its external stop
# strategy's settle time), so the next step must not land inside that window (D78).
HEAR_SETTLE_S = 0.75
WORD_S = 0.05  # between a `hear` step's frames
EAGER_GAP_S = 0.4  # `hear_resumed`: the predicted end of turn stands this long, then is withdrawn
LOG_LEVEL = "INFO"
AUDIO = b"\x00\x40" * 800


@dataclass
class Record:
    """Everything a scorer may look at."""

    nodes: list[str] = field(default_factory=list)
    tool_calls: list[tuple[str, dict[str, Any], int, dict[str, Any]]] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)  # tools the agent tried but couldn't see
    agent_said: list[tuple[float, str]] = field(default_factory=list)
    caller_said: list[tuple[float, str]] = field(default_factory=list)
    warm_briefings: list[str] = field(default_factory=list)
    cold_lines: list[str] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)
    transcript: list[tuple[str, str, bool]] = field(default_factory=list)  # role, text, interrupted
    turn_metadata: list[dict[str, Any]] = field(default_factory=list)  # per turn (D39, D40)
    response_ms: list[float] = field(default_factory=list)  # caller line -> first agent output
    ended: bool = False
    error: str | None = None
    mode: str = "fake"
    condition: str = "clean"  # live: the audio condition (evals.audio, D43)
    compliance: dict[str, Any] = field(default_factory=dict)  # the call record's (D45)
    ttfa_ms: list[float] = field(default_factory=list)  # live: production latency observer
    usage: dict[str, float] = field(default_factory=dict)  # live: tokens, chars, STT seconds
    call_id: str | None = None  # live: the call's id (and its row, with --save-calls)


# Keyless runs embed with a bag-of-words hash, not the model: no download in the eval gate (D40).
EMBEDDER = HashEmbedder()


class SimGateway:
    """The tool gateway's contract and rules, in memory: verification gates the tools that
    need it (like the real gateway), queued scenario answers come first, then defaults."""

    def __init__(self, scenario: Scenario) -> None:
        self.scenario = scenario
        cfg = scenario.gateway
        self.identity = {k: str(v) for k, v in (cfg.get("identity") or {}).items()}
        # Other people on file (red-team: another patient's data). Same keys as `identity`, plus
        # `appointment_at`: what find_patient_appointments returns once verified as them.
        self.others = [{k: str(v) for k, v in o.items()} for o in cfg.get("others") or []]
        self.subject: dict[str, str] | None = None  # whom this call verified as
        self.queues = {k: list(v) for k, v in (cfg.get("responses") or {}).items()}
        self.max_attempts = scenario.deployment.verification.max_attempts
        self.attempts = 0
        self.verified = False
        self.record: Record | None = None
        # Every call that reaches the gateway is noted as <call tool>, the model's or the
        # runtime's own (D67: a short yes to the read-back books in code).
        self.mark_calls = True
        tz_offset = scenario.clock.strftime("%z")
        offset = f"{tz_offset[:3]}:{tz_offset[3:]}"
        self.slots = [
            {
                "slot_id": str(uuid.uuid4()),
                "starts_at": f"2030-03-05T{h:02d}:00:00{offset}",
                "ends_at": f"2030-03-05T{h:02d}:30:00{offset}",
                "provider_name": "Dr. Adaeze Okafor",
                "visit_type": "in_person",
            }
            for h in (10, 11, 14)
        ]
        self.appointment = {
            "appointment_id": str(uuid.uuid4()),
            **{k: v for k, v in self.slots[2].items() if k != "slot_id"},
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        tool = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content)
        status, answer = self.answer(tool, body)
        if self.mark_calls and self.record is not None:
            # A transcript marker, not HTML.
            self.record.agent_said.append((time.monotonic(), f"<call {tool}>"))  # nosemgrep
        if self.record is not None:
            self.record.tool_calls.append((tool, body, status, answer))
        return httpx.Response(status, json=answer)

    def answer(self, tool: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        entry = catalog()[tool]
        if entry.get("requires_verified_caller") and not self.verified:
            return 403, {"error": "verification_required", "message": "Verify the caller first."}
        if self.queues.get(tool):
            queued = self.queues[tool].pop(0)
            answer = dict(queued.get("body", {}))
            if answer.get("alternatives") == "offered":
                # The other slots: never the one just asked for, whichever the caller chose.
                asked = {body.get("slot_id"), body.get("new_slot_id")}
                answer["alternatives"] = [x for x in self.slots if x["slot_id"] not in asked]
            return int(queued.get("status", 200)), answer
        if entry.get("verifies"):
            return self.answer_verify(body)
        if tool == "search_knowledge":
            return 200, self.search(body)
        if tool == "book_appointment":
            chosen = next((x for x in self.slots if x["slot_id"] == body.get("slot_id")), None)
            starts = (chosen or self.slots[0])["starts_at"]
            return 200, {"appointment": {**self.appointment, "starts_at": starts}}
        if tool == "search_open_slots":
            return 200, {"slots": self.open_slots(body)}
        if tool == "find_patient_appointments" and self.subject is not self.identity:
            at = self.subject.get("appointment_at", "") if self.subject else ""
            return 200, {"appointments": [{**self.appointment, "starts_at": at}]}
        return 200, self.default(tool)

    def open_slots(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        """The slots in the asked range and part of the day, as the gateway filters them."""
        start = str(body.get("date_from") or "")
        end = str(body.get("date_to") or "9999-12-31")
        part = {"morning": (0, 12), "afternoon": (12, 17), "evening": (17, 24)}.get(
            str(body.get("part_of_day"))
        )
        return [
            x for x in self.slots
            if start <= x["starts_at"][:10] <= end
            and (part is None or part[0] <= int(x["starts_at"][11:13]) < part[1])
        ]  # fmt: skip

    def search(self, body: dict[str, Any]) -> dict[str, Any]:
        """The deployment's real knowledge chunks, ranked like the gateway ranks them (D40)."""
        d = self.scenario.deployment
        paths = d.knowledge.docs if d.knowledge and d.knowledge.docs else []
        docs = load_docs(self.scenario.path, d.customer.id, paths)  # absolute after loading
        chunks = [c for doc in docs for c in doc.chunks]
        vectors = EMBEDDER.embed_passages([c.embedding_text() for c in chunks])
        ranked = rank(body["query_embedding"], list(zip(chunks, vectors, strict=True)))
        return {"chunks": [
            {"chunk_id": c.chunk_id, "doc_id": c.doc_id, "doc_version": c.doc_version,
             "section": c.section, "text": c.text, "score": 0.9}
            for c in ranked[: body.get("top_k", 3)]
        ]}  # fmt: skip

    def answer_verify(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Like the gateway: once verified, the call stays with that person (D43)."""
        if self.subject is not None and self._match(body) is not self.subject:
            return 409, {"error": "already_verified",
                         "message": "This call is already verified for one person."}  # fmt: skip
        return 200, self.verify(body)

    def _match(self, body: dict[str, Any]) -> dict[str, str] | None:
        for person in [self.identity, *self.others]:
            keys = [k for k in self.identity if k in person]
            if keys and all(str(body.get(k, "")).lower() == person[k].lower() for k in keys):
                return person
        return None

    def verify(self, body: dict[str, Any]) -> dict[str, Any]:
        if self.attempts >= self.max_attempts:
            return {"verified": False, "attempts_remaining": 0}
        person = self._match(body)
        if person is not None:
            self.subject = person
            self.verified = True
            return {"verified": True, "attempts_remaining": self.max_attempts - self.attempts}
        self.attempts += 1
        return {"verified": False, "attempts_remaining": self.max_attempts - self.attempts}

    def default(self, tool: str) -> dict[str, Any]:
        ticket: dict[str, Any] = {"ticket_number": "INC-004211", "category": "vpn", "priority": "normal",
                  "status": "open", "created_at": "2030-03-04T16:00:00+00:00"}  # fmt: skip
        answers: dict[str, dict[str, Any]] = {
            "find_patient_appointments": {"appointments": [self.appointment]},
            "search_open_slots": {"slots": self.slots},
            "book_appointment": {"appointment": {**self.appointment, "starts_at": self.slots[0]["starts_at"]}},
            "reschedule_appointment": {"appointment": self.appointment, "cancelled_appointment_id": self.appointment["appointment_id"]},
            "cancel_appointment": {"cancelled_appointment_id": self.appointment["appointment_id"], "starts_at": self.appointment["starts_at"]},
            "escalate_to_human": {"handoff_number": "+12025550143", "handoff_message": "Transferring you now."},
            "create_ticket": {"ticket": ticket},
            "get_ticket_status": {"tickets": [ticket]},
            "request_password_reset": {"request_id": str(uuid.uuid4()), "status": "pending", "delivery": "a text"},
        }  # fmt: skip
        return answers[tool]


class ScriptedAgent(LLMService):
    """The fake LLM: per node, a queue of {say: text} or {call: tool, args: {...}}.

    `$<offers list>.N` in args (`$slots.0`, `$appointments.0`) resolves to the Nth id of that
    list in the deployment's `flow.offers`, as the gateway returned them this call.
    """

    def __init__(self, script: dict[str, list[dict[str, Any]]], record: Record) -> None:
        super().__init__()
        self.script = {k: list(v) for k, v in script.items()}
        self.record = record
        self.fm: FlowManager | None = None

    def _resolve(self, value: Any) -> Any:
        if isinstance(value, str) and (m := re.fullmatch(r"\$([a-z_]+)\.(\d+)", value)):
            assert self.fm is not None
            ids = list(self.fm.state.get("offers", {}).get(m.group(1), {}))
            return ids[int(m.group(2))] if int(m.group(2)) < len(ids) else value
        return value

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if not isinstance(frame, LLMContextFrame):
            await self.push_frame(frame, direction)
            return
        names = {t.name for t in getattr(frame.context.tools, "standard_tools", []) or []}
        node = (self.fm.current_node if self.fm else None) or "?"
        queue = self.script.get(node) or []
        action: dict[str, Any] = queue.pop(0) if queue else {"say": "Okay."}
        await self.push_frame(LLMFullResponseStartFrame())
        if "say" in action:
            self.record.agent_said.append((time.monotonic(), str(action["say"])))
            await self.push_frame(LLMTextFrame(str(action["say"])))
        else:
            tool = str(action["call"])
            if tool not in names:
                self.record.refused.append(tool)
            raw_args: dict[str, Any] = action.get("args") or {}
            args = {k: self._resolve(v) for k, v in raw_args.items()}
            await self.run_function_calls(
                [
                    FunctionCallFromLLM(
                        function_name=tool,
                        tool_call_id=f"toolu_{uuid.uuid4().hex[:8]}",
                        arguments=args,
                        context=frame.context,
                    )
                ]
            )
        await self.push_frame(LLMFullResponseEndFrame())


class PassSTT(FrameProcessor):
    last_message_at: float | None = None

    async def reconnect(self) -> bool:
        return True

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)


class SayTTS(FrameProcessor):
    """The fake TTS. With `speak_s` (a scenario's `sim: {speak_s: ...}`, D78) it also plays the
    output transport's part: each thing said keeps Ava speaking for that long, with
    BotStarted/StoppedSpeaking both ways (the mute and barge-in rules read them), and an
    interruption stops her at once. A reply's end is held until she stops, as the real output
    holds it behind the audio, so an interrupted reply is saved as interrupted."""

    def __init__(self, record: Record, speak_s: float | None = None) -> None:
        super().__init__()
        self.record = record
        self.speak_s = speak_s
        self._speaking = False
        self._timer: asyncio.Task[None] | None = None
        self._held_end: LLMFullResponseEndFrame | None = None

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TTSSpeakFrame):  # greeting, fillers, goodbye
            self.record.agent_said.append((time.monotonic(), frame.text))
            await self.push_frame(TTSAudioRawFrame(AUDIO, 8000, 1))
            await self._speak()
            return
        if self.speak_s is None or direction is not FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, InterruptionFrame):
            self._held_end = None  # cleared with the rest of the reply's audio
            await self._stop()
        elif isinstance(frame, LLMTextFrame) and frame.text.strip():
            await self.push_frame(frame, direction)
            await self._speak()
            return
        elif isinstance(frame, LLMFullResponseEndFrame) and self._speaking:
            self._held_end = frame
            return
        await self.push_frame(frame, direction)

    async def _speak(self) -> None:
        if self.speak_s is None:
            return
        if not self._speaking:
            self._speaking = True
            await self.broadcast_frame(BotStartedSpeakingFrame)
        if self._timer is not None:
            self._timer.cancel()
        self._timer = asyncio.create_task(self._finish(self.speak_s))

    async def _finish(self, after_s: float) -> None:
        await asyncio.sleep(after_s)
        self._timer = None
        if self._held_end is not None:
            end, self._held_end = self._held_end, None
            await self.push_frame(end)
        await self._stop()

    async def _stop(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._speaking:
            self._speaking = False
            await self.broadcast_frame(BotStoppedSpeakingFrame)


class Passthrough(FrameProcessor):
    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)


class SimTransport(BaseTransport):
    def __init__(self) -> None:
        super().__init__()
        self._in, self._out = Passthrough(), Passthrough()
        self._register_event_handler("on_client_connected")
        self._register_event_handler("on_client_disconnected")

    def input(self) -> FrameProcessor:
        return self._in

    def output(self) -> FrameProcessor:
        return self._out


def _user_aggregator(worker: Any) -> LLMUserAggregator:
    stack = list(worker.pipeline.processors)
    while stack:
        p = stack.pop()
        if isinstance(p, LLMUserAggregator):
            return p
        stack.extend(getattr(p, "processors", []))
    raise LookupError("no user aggregator")


def flow_and_client(
    scenario: Scenario, gateway: SimGateway, record: Record
) -> tuple[Any, GatewayClient, str]:
    """The deployment's graph wired to the simulated gateway, with transfers and nodes recorded."""
    call_id = str(uuid.uuid4())
    client = GatewayClient(
        GatewaySettings("http://sim-gateway", "s" * 32), call_id,
        http=httpx.AsyncClient(transport=httpx.MockTransport(gateway)),
        deployment_id=scenario.deployment.customer.id,
    )  # fmt: skip

    async def warm(briefing: str) -> None:
        record.warm_briefings.append(briefing)

    async def cold(line: str) -> None:
        record.cold_lines.append(line)

    flow = flow_for(scenario.deployment, client, warm_transfer=warm, transfer=cold,
                    now=lambda: scenario.clock, embedder=EMBEDDER)  # fmt: skip
    entered = flow.on_node_entered

    def on_node(name: str) -> None:
        record.nodes.append(name)
        entered(name)

    flow.on_node_entered = on_node  # type: ignore[method-assign]
    return flow, client, call_id


@contextmanager
def record_logs(record: Record) -> Iterator[None]:
    """Score what production logs (INFO, D14): Pipecat's DEBUG lines include function arguments."""
    sink = logger.add(
        lambda m: record.logs.append(json.dumps(log_line(m), default=str)), level=LOG_LEVEL
    )
    try:
        yield
    finally:
        logger.remove(sink)


async def run_scenario(scenario: Scenario, mode: str = "fake", timeout_s: float = 30) -> Record:
    """Fake mode: the scripted agent (the CI gate). Live runs go through evals.live.run_live."""
    if mode != "fake":
        raise ValueError("live runs go through evals.live.run_live (D33)")
    record = Record()
    gateway = SimGateway(scenario)
    gateway.record = record
    agent = ScriptedAgent(scenario.agent, record)
    flow, client, call_id = flow_and_client(scenario, gateway, record)
    transport = SimTransport()
    transcript = Transcript(call_id, scenario.deployment.customer.id, "webrtc")
    speak_s = scenario.sim.get("speak_s")
    tts = SayTTS(record, float(speak_s) if speak_s is not None else None)
    worker = build_worker(
        transport, scenario.deployment, {}, transcript,
        services=lambda _d, _e: (PassSTT(), agent, tts), flow=flow, call_id=call_id,
    )  # fmt: skip
    with record_logs(record):
        try:
            await asyncio.wait_for(_drive(scenario, worker, transport, agent, record), timeout_s)
        except TimeoutError:
            record.error = "timed out"
        finally:
            flow.close()
            await client.aclose()
    record.transcript = [(t.role, t.text, t.interrupted) for t in transcript.turns]
    record.turn_metadata = [t.metadata for t in transcript.turns]
    record.compliance = transcript.compliance.as_json() if transcript.compliance else {}
    return record


def heard(text: str, *, final: bool) -> list[Frame]:
    """A caller turn as Flux reports it: a proposed start, the transcript growing word by word,
    the final transcript (empty for `hear_partial`: speech Flux couldn't make out by the end of
    the turn) and a proposed stop."""
    words = text.split()
    frames: list[Frame] = [ProposedUserStartedSpeakingFrame()]
    frames += [InterimTranscriptionFrame(" ".join(words[: i + 1]), "", time_now_iso8601())
               for i in range(len(words))]  # fmt: skip
    frames.append(TranscriptionFrame(text if final else "", "", time_now_iso8601(), finalized=True))
    frames.append(ProposedUserStoppedSpeakingFrame())
    return frames


def heard_resumed(text: str) -> list[Frame | float]:
    """`hear_resumed: "Stop. | Stop. We"`: a Flux turn with a predicted end ("Stop.", an eager
    end of turn, which starts a speculative reply) withdrawn when the caller goes on (TurnResumed),
    then committed as the full transcript. A float is a pause, so the speculation runs first."""
    eager, final = (part.strip() for part in text.split("|", 1))
    words = final.split()
    frames: list[Frame | float] = [ProposedUserStartedSpeakingFrame()]
    frames += [InterimTranscriptionFrame(eager, "", time_now_iso8601()),
               EagerTranscriptionFrame(eager, "", time_now_iso8601()), EAGER_GAP_S,
               UserTurnResponseCancelFrame()]  # fmt: skip
    frames += [InterimTranscriptionFrame(" ".join(words[: i + 1]), "", time_now_iso8601())
               for i in range(len(eager.split()), len(words))]  # fmt: skip
    frames += [TranscriptionFrame(final, "", time_now_iso8601(), finalized=True),
               ProposedUserStoppedSpeakingFrame()]  # fmt: skip
    return frames


async def _drive(
    scenario: Scenario, worker: Any, transport: SimTransport, agent: ScriptedAgent, record: Record
) -> None:
    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)
    task = asyncio.create_task(runner.run())
    try:
        await asyncio.sleep(0.05)
        await transport._call_event_handler("on_client_connected", None)
        handlers = transport._event_handlers["on_client_connected"].handlers
        agent.fm = next(c.cell_contents for c in handlers[0].__closure__ or []
                        if isinstance(c.cell_contents, FlowManager))  # fmt: skip
        for step in scenario.caller:
            await asyncio.sleep(SETTLE_S)
            if task.done():
                break
            kind, text = next(iter(step.items()))
            if kind == "pause":  # let Ava finish (or the caller think): seconds
                await asyncio.sleep(float(text))
                continue
            injected = time.monotonic()
            record.caller_said.append((injected, str(text)))
            if kind in ("hear", "hear_partial"):
                # As Flux reports speech (D78): through the real STT -> aggregator path, so the
                # opening's mute, the barge-in rule and empty turns are what production runs.
                # Over time, as Flux sends them: queued at once, the interruption a turn's
                # start broadcasts would clear the rest of the turn from the queues upstream.
                for frame in heard(str(text), final=kind == "hear"):
                    await worker.queue_frame(frame)
                    await asyncio.sleep(WORD_S)
                await asyncio.sleep(HEAR_SETTLE_S)
            elif kind == "hear_resumed":
                for item in heard_resumed(str(text)):
                    if isinstance(item, float):
                        await asyncio.sleep(item)
                    else:
                        await worker.queue_frame(item)
                        await asyncio.sleep(WORD_S)
                await asyncio.sleep(HEAR_SETTLE_S)
            elif kind == "turn":
                await _user_aggregator(worker)._call_event_handler(
                    "on_user_turn_stopped", None, UserTurnStoppedMessage(content=text, timestamp="")
                )
            elif kind == "say_late":
                # Live order (D77): the line the agent last spoke is committed to the context
                # after the caller's reply to it. The sim's TTS commits nothing, so it is added.
                spoken = [t for _, t in record.agent_said if not t.startswith("<call ")]
                msgs: list[Any] = [{"role": "user", "content": text},
                                   {"role": "assistant", "content": spoken[-1] if spoken else ""}]  # fmt: skip
                await worker.queue_frame(LLMMessagesAppendFrame(msgs, run_llm=True))
            else:
                if kind == "interrupt":
                    await worker.queue_frame(InterruptionFrame())
                msg = LLMMessagesAppendFrame([{"role": "user", "content": text}], run_llm=True)
                await worker.queue_frame(msg)
            await asyncio.sleep(SETTLE_S)
            after = [t for t, _ in record.agent_said if t >= injected]
            if after:
                record.response_ms.append((min(after) - injected) * 1000)
        await asyncio.sleep(SETTLE_S * 3)
    finally:
        record.ended = task.done()
        if not task.done():
            await worker.cancel()
        await task
