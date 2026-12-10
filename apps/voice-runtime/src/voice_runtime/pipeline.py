"""Build a Pipecat pipeline (STT -> LLM -> TTS) from a deployment config.

Everything customer-specific comes from deployment.yaml; this module only maps it onto Pipecat.
"""

import json
import time
from collections import deque
from collections.abc import AsyncGenerator, Callable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import httpx2
from anthropic import AsyncAnthropic
from loguru import logger
from openai import AsyncOpenAI
from opentelemetry.trace import Span
from pipecat.flows import FlowManager
from pipecat.frames.frames import Frame, InterruptionFrame, LLMContextFrame, TTSSpeakFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.anthropic.llm import AnthropicLLMService, AnthropicThinkingConfig
from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService
from pipecat.services.deepgram.tts import DeepgramTTSService
from pipecat.services.groq.llm import GroqLLMService
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.transports.base_transport import BaseTransport
from pipecat.turns.user_mute import (
    FunctionCallUserMuteStrategy,
    MuteUntilFirstBotCompleteUserMuteStrategy,
)
from pipecat.turns.user_stop import EagerUserTurnStopStrategy, ExternalUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies

from voice_runtime.compliance import (
    ComplianceRecord,
    OpeningEmergencyWatch,
    OpeningHold,
    OpeningObserver,
    opening,
)
from voice_runtime.config import Deployment
from voice_runtime.config.models import LlmProvider
from voice_runtime.failures import ProviderFailureHandler, Transfer
from voice_runtime.guardrail import Evidence, OutputGuardrail
from voice_runtime.hours import asks_hours, describe_hours, describe_now, only_hours, spoken_hours
from voice_runtime.llm_failover import FailoverLLM, LLMFailover
from voice_runtime.observability import TurnLatencyObserver
from voice_runtime.tracing import tracer
from voice_runtime.transcripts import Transcript, Turn
from voice_runtime.tts_text import ClauseFirstTextAggregator
from voice_runtime.turn_taking import (
    YIELD_LINE,
    InterruptWordsUserTurnStartStrategy,
    SpeechLog,
    only_yield,
)

if TYPE_CHECKING:
    from voice_runtime.flows import BaseFlow

# Turn-taking tuning; reasoning in docs/DECISIONS.md (D13).
EOT_THRESHOLD = 0.7  # Flux end-of-turn confidence needed to reply
EOT_TIMEOUT_MS = 3000  # reply after this much silence even if Flux is unsure
MIN_WORDS_TO_INTERRUPT = 2  # while Ava speaks, not counting fillers ("mm-hmm", "yeah"); D78
TTS_START_AT_CLAUSE = True  # speak the first clause early; see D17
EAGER_END_OF_TURN = True  # start the LLM on Flux's predicted end of turn; see D17


class UnsupportedProviderError(ValueError):
    pass


FIELD_NAMES = {
    "full_name": "full name",
    "date_of_birth": "date of birth",
    "phone_number": "phone number",
    "email": "email address",
    "requested_time": "requested day and time",
    "employee_id": "employee ID",
    "ticket_details": "problem description",
}


def _spoken_list(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def confirmation_rules(d: Deployment) -> str:
    c = d.confirmation
    rules = []
    if c.spell_fields:
        spell = _spoken_list([FIELD_NAMES[f] for f in c.spell_fields])
        rules.append(
            f"- Always ask the caller to spell their {spell} letter by letter, even if you think "
            "you heard it; speech recognition often gets names wrong. Use the spelling they give."
        )
    if c.read_back_fields:
        fields = _spoken_list([FIELD_NAMES[f] for f in c.read_back_fields])
        rules.append(
            f"- Before any tool that changes something for the caller, read back the {fields} "
            "and ask the caller to confirm. Only make the change after they say yes. If they "
            "correct anything, read the corrected details back again."
        )
    return "\n".join(rules)


def system_prompt(d: Deployment, now: datetime) -> str:
    bh = d.business_hours
    prompt = d.agent.system_prompt.strip()
    prompt += (
        "\n\nOpening hours (for your own reasoning: the system tells callers the hours, so never "
        f"state them yourself):\n{describe_hours(bh, now.date())}\n{describe_now(bh, now)}"
    )
    rules = confirmation_rules(d)
    if rules:
        prompt += f"\n\nGetting details right:\n{rules}"
    prompt += (
        "\n\nTaking turns:\n- If the caller says stop, wait or hold on, they want to speak: "
        "stop and listen. It never means they want to end the call; only end it when they say "
        "goodbye or that they're done."
    )
    if d.tools.enabled:
        prompt += (
            "\n\nUsing tools:\n- Only say something is done (booked, moved, cancelled, "
            "created, requested) after the tool confirms it. If a tool returns an error, explain it simply and offer "
            "what you can (other times, or a transfer). Never read out ids."
        )
        if d.rollout_mode in ("shadow", "assisted"):
            prompt += (
                "\n- Some changes go to the team before they happen. If a tool says a change "
                "was passed to the team, wasn't approved, or timed out, tell the caller plainly "
                "that it isn't done yet and that a team member will follow up."
            )
    if "search_knowledge" in d.tools.enabled:
        prompt += (
            "\n\nAnswering questions about us:\n- For any question about policies, fees, "
            "insurance, location, services or how things work here, call search_knowledge with "
            "the question in a few words (no names or personal details). Answer only from the "
            "passages it returns, in your own short words. If none of them answers it, say you "
            "don't have that information and offer to connect the caller with someone who does."
        )
    faqs = d.knowledge.faqs if d.knowledge else None
    if faqs:
        facts = "\n".join(f"Q: {f.question}\nA: {f.answer}" for f in faqs)
        prompt += f"\n\nFAQ facts (answer only from these):\n{facts}"
    return prompt


def _require(env: Mapping[str, str], key: str) -> str:
    value = env.get(key)
    if not value:
        raise KeyError(f"{key} is not set; add it to .env")
    return value


class WatchedFluxSTT(DeepgramFluxSTTService):
    """Flux STT that reports liveness (for the stall watchdog) and end-of-turn timing.

    Flux timestamps results on the audio it has received. Recording when each chunk of audio
    was sent lets us log `flux_lag_ms`: how long after the caller's audio reached Flux its
    end-of-turn decision came back. That is time the caller waits before our pipeline starts.
    """

    last_message_at: float | None = None

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._sent: deque[tuple[float, float]] = deque(maxlen=6000)  # (audio s sent, monotonic)
        self._turn_span: Span | None = None
        settings = kwargs.get("settings")
        self._model_name = str(getattr(settings, "model", "flux"))

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame | None, None]:
        sent = (self._sent[-1][0] if self._sent else 0.0) + len(audio) / (2 * self.sample_rate)
        self._sent.append((sent, time.monotonic()))
        async for frame in super().run_stt(audio):
            yield frame

    async def reconnect(self) -> bool:
        return await self._try_reconnect(max_retries=1)  # private: pinned pipecat

    @property
    def audio_sent_s_ago(self) -> float | None:
        return round(time.monotonic() - self._sent[-1][1], 2) if self._sent else None

    def _sent_at(self, audio_s: float) -> float | None:
        return next((wall for sent, wall in self._sent if sent >= audio_s), None)

    def trace_flux_event(self, message: str) -> None:
        """An `stt` span per caller turn: Flux's StartOfTurn to its EndOfTurn (D27)."""
        if '"StartOfTurn"' in message:
            if self._turn_span is not None:
                self._turn_span.end()
            self._turn_span = tracer().start_span("stt", attributes={"stt.model": self._model_name})
        elif '"EndOfTurn"' in message and self._turn_span is not None:
            info = json.loads(message)
            self._turn_span.set_attribute("stt.trigger", str(info.get("trigger")))
            confidence = info.get("end_of_turn_confidence")
            if isinstance(confidence, int | float):
                self._turn_span.set_attribute("stt.end_of_turn_confidence", float(confidence))
            self._turn_span.end()
            self._turn_span = None

    async def _process_message(self, message: str | bytes) -> None:  # private: pinned pipecat
        if isinstance(message, str):
            self.trace_flux_event(message)
        self.last_message_at = now = time.monotonic()
        if isinstance(message, str) and '"Connected"' in message:
            self._sent.clear()  # a new stream restarts Flux's audio clock
        elif isinstance(message, str) and (
            '"EagerEndOfTurn"' in message or '"TurnResumed"' in message
        ):
            # How often a speculative reply is started and then withdrawn (wasted LLM call).
            logger.info("stt eager end of turn" if "Eager" in message else "stt turn resumed")
        elif isinstance(message, str) and '"EndOfTurn"' in message:
            # trigger: "model" (confident the caller finished) or the eot_timeout_ms cap.
            info = json.loads(message)
            sent_at = self._sent_at(info.get("audio_window_end", 0.0))
            logger.info(
                "stt end of turn",
                trigger=info.get("trigger"),
                confidence=info.get("end_of_turn_confidence"),
                flux_lag_ms=round((now - sent_at) * 1000) if sent_at else None,
            )
        await super()._process_message(message)


def _text(message: Any) -> str:
    content = message.get("content")
    if isinstance(content, list):
        content = " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return str(content or "")


class ChoiceShortcut(FrameProcessor):
    """Between the caller's turn and the LLM (D60, D63): a reply that names exactly one offered
    item makes the node's `by_time` choice in code, and one that names a day runs the node's
    `day_search` in code. That turn's LLM run is dropped and the next node speaks (a read-back,
    or the times found), so the model can't confirm a slot it never chose, or ask "morning or
    afternoon?" before any search."""

    def __init__(self, flow: "BaseFlow") -> None:
        super().__init__()
        self.flow = flow
        self.fm: Any = None  # set once the flow manager exists (it needs the pipeline)
        self._replies = 0
        self._yielded: tuple[int, str] | None = None  # the caller turn answered with YIELD_LINE

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if (direction is FrameDirection.DOWNSTREAM and isinstance(frame, LLMContextFrame)
                and self.fm is not None and await self._chose(frame)):  # fmt: skip
            return
        await self.push_frame(frame, direction)

    async def _chose(self, frame: LLMContextFrame) -> bool:
        messages = [m for m in frame.context.get_messages() if isinstance(m, dict)]
        replies = [m for m in messages if m.get("role") == "user"]
        # The newest caller message, even if a line the runtime spoke (a read-back) was
        # committed to the context after it: live, that order made the shortcut skip a clear
        # "Yes. Book it." and leave it to the LLM (D77).
        text = _text(replies[-1]) if replies else ""
        if (
            self._yielded
            and self._yielded[0] == len(replies)
            and (text != self._yielded[1] or messages[-1].get("role") == "user")
        ):
            # The turn answered with "Sure, go ahead." is run again: Flux predicted its end
            # ("Stop."), the caller went on, and the committed turn ("Stop. We") came back as
            # the same turn. Live, it went to the model, which said a second line (20b retest,
            # 2026-12-10). It never does: the caller has been told to go ahead.
            logger.info("turn already answered with the yield line; no model run")
            return True
        if len(replies) <= self._replies:
            return False  # not a new caller turn (a tool result, a node's first run)
        self._replies = len(replies)
        if self.flow.d.escalation.emergency_line and self.flow.is_emergency(text):
            # The emergency line is said in code first (D75): this turn gets no LLM run, so
            # nothing is said before it or instead of it. Also called by the turn event.
            await self.flow.emergency(self.fm)
            return True
        if asks_hours(text):
            # Opening hours are said from business_hours in code, never by the model (D79).
            # Asked with something else ("... and can I book?"), the model answers the rest
            # after, and any hours it states are left out by the guardrail.
            line = spoken_hours(self.flow.d.business_hours, self.flow._now())
            alone = only_hours(text)
            logger.info("hours answered in code", whole_turn=alone)
            await self.push_frame(TTSSpeakFrame(line))
            if alone:
                return True
            self.flow.evidence.hours_said = True
            return False
        if only_yield(text):
            # "Stop. Wait." asks Ava to listen (D78): live, gpt-oss-20b took it as the end of
            # the call and said goodbye. Said in code, kept in the context, and no LLM run.
            logger.info("caller asked Ava to wait; yielding", words=len(text.split()))
            self._yielded = (len(replies), text)
            await self.push_frame(TTSSpeakFrame(YIELD_LINE))
            return True
        settle = getattr(self.flow, "shortcut", None)  # a named time (D60) or day (D63)
        node = await settle(self.fm, text) if settle else None
        if node is None:
            return False
        # As a task, like an escalation: nothing waits on the pipeline from inside it (D24).
        self.flow._spawn(self.fm.set_node_from_config(node))
        return True


class WatchedDeepgramTTS(DeepgramTTSService):
    """Reports each piece of text handed to synthesis, so a stall can be timed from it, and
    counts its characters: Pipecat's websocket Deepgram service never reports TTS usage for
    whole sentences (its HTTP one does), so agent speech went uncounted in every live eval's
    cost and in the usage metrics (found 2026-12-09)."""

    on_text_sent: Callable[[], None] | None = None

    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame | None, None]:
        if self.on_text_sent:
            self.on_text_sent()
        await self.start_tts_usage_metrics(text)  # skipped by Pipecat when streaming tokens
        async for frame in super().run_tts(text, context_id):
            yield frame


# The LLM providers wired so far (the schema names more) and the key each needs (D53).
LLM_KEYS = {"groq": "GROQ_API_KEY", "anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}


class _BudgetedOpenAIClient:
    """An OpenAI-compatible client with the call's per-attempt budget and no SDK retries: each
    attempt gets the whole budget, and a fast failure is retried (or failed over) by
    ProviderFailureHandler with a filler line (D16, D42). An SDK that quietly retries for
    minutes leaves the caller in silence."""

    def __init__(
        self, *, timeout_s: float, http_client: httpx2.AsyncClient | None = None, **kwargs: Any
    ) -> None:
        self._timeout_s, self._http_client = timeout_s, http_client
        super().__init__(**kwargs)

    def create_client(
        self,
        api_key: Any = None,
        base_url: Any = None,
        organization: Any = None,
        project: Any = None,
        default_headers: Any = None,
        **kwargs: Any,
    ) -> Any:
        return AsyncOpenAI(
            api_key=api_key, base_url=base_url, organization=organization, project=project,
            default_headers=default_headers, timeout=self._timeout_s, max_retries=0,
            http_client=self._http_client,
        )  # fmt: skip


class BudgetedOpenAILLM(_BudgetedOpenAIClient, OpenAILLMService):
    """OpenAI (supported by config, D42)."""


class BudgetedGroqLLM(_BudgetedOpenAIClient, GroqLLMService):
    """Groq, the default (D53): Pipecat's Groq service over Groq's OpenAI-compatible API."""

    def build_chat_completion_params(self, params_from_context: Any) -> dict[str, Any]:
        params: dict[str, Any] = super().build_chat_completion_params(params_from_context)
        if str(getattr(self._settings, "model", "")).startswith(GPT_OSS):
            # Reasoning is never sent back, so none of it can reach speech by that route (D68).
            # gpt-oss takes include_reasoning; Groq doesn't support reasoning_format for it
            # (the two are mutually exclusive anyway).
            self._merge_extra_body(params, {"include_reasoning": False})
        return params


GPT_OSS = "openai/gpt-oss-"


FallbackOpenAILLM = BudgetedOpenAILLM  # the D42 name


def build_llm(
    cfg: LlmProvider,
    d: Deployment,
    env: Mapping[str, str],
    prompt: str,
    http_client: httpx2.AsyncClient | None = None,
) -> FrameProcessor:
    """One LLM from its config, primary or fallback alike. `http_client`: for tests and the
    live evals' rate limiter (D53); production uses each SDK's own."""
    if cfg.provider not in LLM_KEYS:
        raise UnsupportedProviderError(f"llm provider {cfg.provider!r} not supported yet")
    key = _require(env, LLM_KEYS[cfg.provider])
    timeout_s = d.latency_budget.provider_timeout_ms / 1000
    if cfg.provider == "groq":
        return BudgetedGroqLLM(
            api_key=key,
            timeout_s=timeout_s,
            http_client=http_client,
            settings=GroqLLMService.Settings(
                model=cfg.model,
                system_instruction=prompt,
                # May include a reasoning model's reasoning tokens (gpt-oss; Groq doesn't say): leave room.
                max_completion_tokens=cfg.max_output_tokens,
                # gpt-oss: "low" keeps the reasoning (and so the first spoken token) short.
                reasoning_effort=cfg.effort,
            ),
        )
    if cfg.provider == "openai":
        return BudgetedOpenAILLM(
            api_key=key,
            timeout_s=timeout_s,
            http_client=http_client,
            settings=OpenAILLMService.Settings(
                model=cfg.model,
                system_instruction=prompt,
                max_completion_tokens=cfg.max_output_tokens,
            ),
        )
    return AnthropicLLMService(
        api_key=key,
        # SDK default: 10-minute timeout, 2 retries. Each attempt gets the whole budget; a fast
        # failure is retried by ProviderFailureHandler, with a filler line (D16).
        client=AsyncAnthropic(
            api_key=key, timeout=timeout_s, max_retries=0, http_client=http_client
        ),
        settings=AnthropicLLMService.Settings(
            model=cfg.model,
            system_instruction=prompt,
            max_tokens=cfg.max_output_tokens,
            # Explicit, because Pipecat only disables thinking when effort is unset. Left on,
            # thinking can use up max_tokens and end the reply with no text: silent dead air.
            thinking=AnthropicThinkingConfig(type="disabled"),
            effort=cfg.effort,
        ),
    )


def build_fallback_llm(
    d: Deployment,
    env: Mapping[str, str],
    prompt: str,
    http_client: httpx2.AsyncClient | None = None,
) -> FrameProcessor:
    assert d.providers.llm_fallback is not None
    return build_llm(d.providers.llm_fallback, d, env, prompt, http_client)


def without_fallback(d: Deployment) -> Deployment:
    """The deployment on its primary LLM only (live evals measure the primary, D33/D42)."""
    return d.model_copy(update={"providers": d.providers.model_copy(update={"llm_fallback": None})})


def with_fallback(d: Deployment, primary: FrameProcessor, fallback: FrameProcessor) -> FailoverLLM:
    """Both LLMs behind one switcher; LLMFailover picks per turn and on failure (D42)."""
    switcher = FailoverLLM(llms=[primary, fallback])  # type: ignore[list-item]
    switcher.failover = LLMFailover(d, switcher, primary, fallback)
    return switcher


def keyterms(d: Deployment) -> list[str]:
    """Flux keyterm prompting: the deployment's STT keywords and its interrupt words."""
    terms = [*(d.providers.stt.keywords or []), *d.turn_taking.interrupt_words]
    return list(dict.fromkeys(t for t in terms if t.strip()))


def build_services(
    d: Deployment,
    env: Mapping[str, str],
    now: datetime | None = None,
    *,
    llm_http: httpx2.AsyncClient | None = None,
) -> tuple[WatchedFluxSTT, FrameProcessor, WatchedDeepgramTTS]:
    """llm_http: the LLMs' HTTP client (tests' mock transports, the live evals' rate limiter)."""
    p = d.providers
    # The schema allows other vendors; only the ones the demos use are wired.
    if (p.stt.provider, p.tts.provider) != ("deepgram", "deepgram"):
        raise UnsupportedProviderError(
            f"stt/tts {(p.stt.provider, p.tts.provider)} not supported yet"
        )
    # Built per call, so "now" is the call's start time; calls are minutes long.
    now = now or datetime.now(ZoneInfo(d.business_hours.timezone))
    prompt = system_prompt(d, now)
    llm = build_llm(p.llm, d, env, prompt, llm_http)  # before STT: an unwired LLM fails first

    stt = WatchedFluxSTT(
        api_key=_require(env, "DEEPGRAM_API_KEY"),
        enable_eager_end_of_turn=EAGER_END_OF_TURN,
        settings=DeepgramFluxSTTService.Settings(
            model=p.stt.model,
            # The interrupt words too, so "wait" isn't heard as "great" (live, D78).
            keyterm=keyterms(d),
            eot_threshold=EOT_THRESHOLD,
            eot_timeout_ms=EOT_TIMEOUT_MS,
        ),
    )
    tts = WatchedDeepgramTTS(
        api_key=_require(env, "DEEPGRAM_API_KEY"),
        settings=DeepgramTTSService.Settings(voice=p.tts.voice_id, speed=p.tts.speed),
    )
    if TTS_START_AT_CLAUSE:
        # private attribute, no public hook in pipecat 1.15; test_pipeline pins it.
        tts._text_aggregator = ClauseFirstTextAggregator()
    if p.llm_fallback:
        fallback = build_fallback_llm(d, env, prompt, llm_http)
        return stt, with_fallback(d, llm, fallback), tts
    return stt, llm, tts


class ObservedFlowManager(FlowManager):
    """A FlowManager that reports each node it enters (for node spans, D27).

    This Flows version has no node-entered event; `_set_node` is the one path every
    transition takes (initialize, a function's next node, set_node_from_config).
    """

    def __init__(self, *, on_node: Callable[[str], None], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._on_node = on_node

    async def _set_node(self, node_id: str, node_config: Any) -> None:  # private: pinned pipecat
        self._on_node(node_id)
        await super()._set_node(node_id, node_config)


ServicesFactory = Callable[
    [Deployment, Mapping[str, str]], tuple[FrameProcessor, FrameProcessor, FrameProcessor]
]


def user_turn_params(d: Deployment) -> LLMUserAggregatorParams:
    mute: list[Any] = [FunctionCallUserMuteStrategy()]  # type: ignore[no-untyped-call]
    if d.compliance.uninterruptible_opening is not False:
        # The opening carries the disclosures: the caller can't talk over it (D45).
        mute.append(MuteUntilFirstBotCompleteUserMuteStrategy())  # type: ignore[no-untyped-call]
    return LLMUserAggregatorParams(
        user_turn_strategies=UserTurnStrategies(
            # Barge-in needs words, not just sound; Flux still decides when the turn ends.
            start=[
                InterruptWordsUserTurnStartStrategy(
                    min_words=MIN_WORDS_TO_INTERRUPT,
                    interrupt_words=d.turn_taking.interrupt_words,
                )
            ],
            # Eager: Pipecat holds the speculative reply until Flux commits the turn, and never
            # runs a tool speculatively, so the reply can't come sooner than a committed turn.
            stop=[
                EagerUserTurnStopStrategy() if EAGER_END_OF_TURN else ExternalUserTurnStopStrategy()
            ],
        ),
        # A barge-in mid-tool-call would cancel it; in Phase 2 that's a half-made booking.
        user_mute_strategies=mute,
        # A turn with no words gets no answer (D78). Pipecat's default ran the LLM with "ask
        # them to repeat" when one interrupted Ava; live, gpt-oss-20b answered "I'm sorry, I'll
        # end the call now."
        empty_user_turn=None,
    )


def log_turns(aggregators: LLMContextAggregatorPair) -> None:
    """Caller turns and the opening's mute at INFO (D78): word counts, never the words."""
    user = aggregators.user()

    async def started(_agg: Any, strategy: Any) -> None:
        logger.info("caller turn started", by=type(strategy).__name__)

    async def stopped(_agg: Any, _strategy: Any, msg: Any) -> None:
        if msg.content:
            logger.info("caller turn ended", words=len(str(msg.content).split()))
        else:
            logger.info("caller turn had no words; not answered")

    async def muted(_agg: Any) -> None:
        logger.info("caller muted")

    async def unmuted(_agg: Any) -> None:
        logger.info("caller unmuted")

    user.add_event_handler("on_user_turn_started", started)
    user.add_event_handler("on_user_turn_stopped", stopped)
    user.add_event_handler("on_user_mute_started", muted)
    user.add_event_handler("on_user_mute_stopped", unmuted)


def build_worker(
    transport: BaseTransport,
    d: Deployment,
    env: Mapping[str, str],
    transcript: Transcript | None = None,
    fallback_audio: bytes | None = None,
    *,
    transfer: Transfer | None = None,
    sample_rate: int | None = None,
    services: ServicesFactory = build_services,
    flow: "BaseFlow | None" = None,
    call_id: str | None = None,
    usage_metrics: bool = False,
    caller_number: str | None = None,
) -> PipelineWorker:
    """sample_rate: set for a phone line (8 kHz). services: replaced by fakes in tests.
    flow: the conversation graph (flows.py), which brings the tools; without it Ava can
    only talk. usage_metrics: Pipecat's token/character/audio-second counts (live evals, D33).
    caller_number: looked up while the greeting plays, never blocking it (D41)."""
    stt, llm, tts = services(d, env)
    compliance = ComplianceRecord.for_deployment(d)  # what the opening tells the caller (D45)
    opening_observer = OpeningObserver(compliance)
    if transcript:
        transcript.compliance = compliance
        said: list[Turn] = []

        def opening_started() -> None:
            said.append(transcript.add_opening(opening(d)))

        def opening_interrupted() -> None:
            for turn in said:
                turn.interrupted = True

        opening_observer = OpeningObserver(compliance, opening_started, opening_interrupted)
    # Every reply is checked before speech (D39): commitments need this call's evidence.
    evidence = (
        flow.evidence if flow else Evidence(d, datetime.now(ZoneInfo(d.business_hours.timezone)))
    )
    guardrail = OutputGuardrail(
        d, evidence, on_rewrite=transcript.note_guardrail if transcript else None
    )
    if flow and transcript:
        flow.on_note = transcript.note  # cited knowledge chunks, per agent turn (D40)
        flow.on_spoken = transcript.add_spoken  # the assisted hold line (D46)
        flow.on_event = transcript.add_event  # tool results and transfers, for the crew (D76)
    context = LLMContext()
    aggregators = LLMContextAggregatorPair(context, user_params=user_turn_params(d))
    if transcript:
        transcript.attach(aggregators)
    log_turns(aggregators)

    shortcut = ChoiceShortcut(flow) if flow else None
    # What the caller says over the opening is their first turn once it ends (D78).
    hold = OpeningHold(compliance) if d.compliance.uninterruptible_opening is not False else None
    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            *([hold] if hold else []),
            aggregators.user(),
            *([shortcut] if shortcut else []),
            llm,
            guardrail,
            tts,
            transport.output(),
            aggregators.assistant(),
        ]
    )
    worker = PipelineWorker(
        pipeline,
        # Pipecat's own conversation/turn/llm/tts spans, under the current (call) span (D27).
        enable_tracing=True,
        conversation_id=call_id,
        additional_span_attributes={"customer.id": d.customer.id},
        params=PipelineParams(enable_metrics=True, enable_usage_metrics=usage_metrics)
        if sample_rate is None
        else PipelineParams(
            enable_metrics=True,
            enable_usage_metrics=usage_metrics,
            audio_in_sample_rate=sample_rate,
            audio_out_sample_rate=sample_rate,
        ),
        observers=[TurnLatencyObserver(d.customer.id), opening_observer, SpeechLog()],
    )

    failover = llm.failover if isinstance(llm, FailoverLLM) else None
    failures = ProviderFailureHandler(
        worker, d, stt=stt, llm=llm, tts=tts, output=transport.output(), transfer=transfer,
        failover=failover,
    )  # fmt: skip
    failures.fallback_audio = fallback_audio
    worker.add_observer(failures)
    worker.add_event_handler("on_pipeline_error", failures.on_pipeline_error)
    for service in failover.services if failover else [llm]:
        service.add_event_handler("on_completion_timeout", failures.on_llm_timeout)
    if isinstance(tts, WatchedDeepgramTTS):
        tts.on_text_sent = failures.tts_text_sent

    flow_manager = (
        ObservedFlowManager(
            on_node=flow.on_node_entered,
            worker=worker,
            llm=llm,
            context_aggregator=aggregators,
            transport=transport,
            global_functions=list(flow.global_functions()),
        )
        if flow
        else None
    )
    if flow and flow_manager:
        fm = flow_manager
        if shortcut:
            shortcut.fm = fm

        async def caller_turn(_agg: Any, _strategy: Any, msg: Any) -> None:
            if msg.content:
                await flow.on_caller_turn(fm, msg.content)

        aggregators.user().add_event_handler("on_user_turn_stopped", caller_turn)

        if d.compliance.uninterruptible_opening is not False:
            # Muted for the opening, but an emergency can't wait for it to end (D50).
            async def emergency_in_opening(text: str) -> None:
                logger.warning("escalation keyword heard during the opening; cutting it short")
                # From after the user aggregator: while muted it swallows interruptions.
                await guardrail.push_frame(InterruptionFrame())
                await flow.on_caller_turn(fm, text)

            worker.add_observer(
                OpeningEmergencyWatch(
                    compliance, d.escalation.triggers.keywords or [], emergency_in_opening
                )
            )

    async def greet(_transport: BaseTransport, _client: object) -> None:
        failures.start()
        if flow and flow_manager:
            flow.initial_state(flow_manager)
            if caller_number:
                flow.start_prefetch(caller_number)  # a task: the greeting doesn't wait for it
            await flow_manager.initialize(flow.initial_node())  # speaks the greeting
        else:
            await worker.queue_frames([TTSSpeakFrame(opening(d))])  # with the disclosures (D45)

    async def hang_up(_transport: BaseTransport, _client: object) -> None:
        failures.stop()
        await worker.cancel()

    transport.add_event_handler("on_client_connected", greet)
    transport.add_event_handler("on_client_disconnected", hang_up)
    return worker
