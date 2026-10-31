"""Build a Pipecat pipeline (STT -> LLM -> TTS) from a deployment config.

Everything customer-specific comes from deployment.yaml; this module only maps it onto Pipecat.
"""

from collections.abc import Mapping
from datetime import datetime
from zoneinfo import ZoneInfo

from anthropic import AsyncAnthropic
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.frames.frames import TTSSpeakFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.services.anthropic.llm import AnthropicLLMService
from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService
from pipecat.services.deepgram.tts import DeepgramTTSService
from pipecat.transports.base_transport import BaseTransport
from pipecat.turns.user_mute import FunctionCallUserMuteStrategy
from pipecat.turns.user_start import MinWordsUserTurnStartStrategy
from pipecat.turns.user_stop import ExternalUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies

from voice_runtime.config import Deployment
from voice_runtime.failures import ProviderFailureHandler
from voice_runtime.hours import describe_hours, describe_now
from voice_runtime.observability import TurnLatencyObserver
from voice_runtime.tools import tools_for
from voice_runtime.transcripts import Transcript

# Turn-taking tuning; reasoning in docs/DECISIONS.md (D13).
EOT_THRESHOLD = 0.7  # Flux end-of-turn confidence needed to reply
EOT_TIMEOUT_MS = 3000  # reply after this much silence even if Flux is unsure
MIN_WORDS_TO_INTERRUPT = 2  # while Ava speaks; "mm-hmm" shouldn't cut her off


class UnsupportedProviderError(ValueError):
    pass


FIELD_NAMES = {
    "full_name": "full name",
    "date_of_birth": "date of birth",
    "phone_number": "phone number",
    "email": "email address",
    "requested_time": "requested day and time",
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
            f"- Before booking, rescheduling or cancelling, read back the {fields} and ask the "
            "caller to confirm. Only record the request after they say yes. If they correct "
            "anything, read the corrected details back again."
        )
    return "\n".join(rules)


def system_prompt(d: Deployment, now: datetime) -> str:
    bh = d.business_hours
    prompt = d.agent.system_prompt.strip()
    prompt += f"\n\nClinic hours:\n{describe_hours(bh, now.date())}\n{describe_now(bh, now)}"
    rules = confirmation_rules(d)
    if rules:
        prompt += f"\n\nGetting details right:\n{rules}"
    faqs = d.knowledge.faqs if d.knowledge else None
    if faqs:
        facts = "\n".join(f"Q: {f.question}\nA: {f.answer}" for f in faqs)
        prompt += f"\n\nClinic FAQ facts (answer only from these):\n{facts}"
    return prompt


def _require(env: Mapping[str, str], key: str) -> str:
    value = env.get(key)
    if not value:
        raise KeyError(f"{key} is not set; add it to .env")
    return value


def build_services(
    d: Deployment, env: Mapping[str, str], now: datetime | None = None
) -> tuple[DeepgramFluxSTTService, AnthropicLLMService, DeepgramTTSService]:
    p = d.providers
    # The schema allows other vendors; Phase 1 only wires the ones the demo uses.
    chosen = (p.stt.provider, p.llm.provider, p.tts.provider)
    if chosen != ("deepgram", "anthropic", "deepgram"):
        raise UnsupportedProviderError(f"stt/llm/tts {chosen} not supported yet")
    # Built per call, so "now" is the call's start time; calls are minutes long.
    now = now or datetime.now(ZoneInfo(d.business_hours.timezone))

    stt = DeepgramFluxSTTService(
        api_key=_require(env, "DEEPGRAM_API_KEY"),
        settings=DeepgramFluxSTTService.Settings(
            model=p.stt.model,
            keyterm=p.stt.keywords or [],
            eot_threshold=EOT_THRESHOLD,
            eot_timeout_ms=EOT_TIMEOUT_MS,
        ),
    )
    anthropic_key = _require(env, "ANTHROPIC_API_KEY")
    llm = AnthropicLLMService(
        api_key=anthropic_key,
        # The SDK default is a 10-minute timeout with 2 retries: minutes of dead air. Fail fast
        # into the apology instead (D16). The timeout also bounds stalls between streamed chunks.
        client=AsyncAnthropic(
            api_key=anthropic_key,
            timeout=d.latency_budget.provider_timeout_ms / 1000,
            max_retries=0,
        ),
        settings=AnthropicLLMService.Settings(
            model=p.llm.model,
            system_instruction=system_prompt(d, now),
            max_tokens=p.llm.max_output_tokens,
        ),
    )
    tts = DeepgramTTSService(
        api_key=_require(env, "DEEPGRAM_API_KEY"),
        settings=DeepgramTTSService.Settings(voice=p.tts.voice_id, speed=p.tts.speed),
    )
    return stt, llm, tts


def user_turn_params() -> LLMUserAggregatorParams:
    return LLMUserAggregatorParams(
        user_turn_strategies=UserTurnStrategies(
            # Barge-in needs words, not just sound; Flux still decides when the turn ends.
            start=[MinWordsUserTurnStartStrategy(min_words=MIN_WORDS_TO_INTERRUPT)],
            stop=[ExternalUserTurnStopStrategy()],
        ),
        # A barge-in mid-tool-call would cancel it; in Phase 2 that's a half-made booking.
        user_mute_strategies=[FunctionCallUserMuteStrategy()],  # type: ignore[no-untyped-call]
    )


def build_worker(
    transport: BaseTransport,
    d: Deployment,
    env: Mapping[str, str],
    transcript: Transcript | None = None,
    fallback_audio: bytes | None = None,
) -> PipelineWorker:
    stt, llm, tts = build_services(d, env)
    tools = tools_for(d)
    context = LLMContext(tools=ToolsSchema(standard_tools=tools)) if tools else LLMContext()
    aggregators = LLMContextAggregatorPair(context, user_params=user_turn_params())
    if transcript:
        transcript.attach(aggregators)

    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            aggregators.user(),
            llm,
            tts,
            transport.output(),
            aggregators.assistant(),
        ]
    )
    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(enable_metrics=True),
        observers=[TurnLatencyObserver(d.customer.id)],
    )

    failures = ProviderFailureHandler(worker, d, stt=stt, llm=llm, tts=tts)
    failures.fallback_audio = fallback_audio
    worker.add_event_handler("on_pipeline_error", failures.on_pipeline_error)
    llm.add_event_handler("on_completion_timeout", failures.on_llm_timeout)

    async def greet(_transport: BaseTransport, _client: object) -> None:
        await worker.queue_frames([TTSSpeakFrame(d.agent.greeting)])

    async def hang_up(_transport: BaseTransport, _client: object) -> None:
        await worker.cancel()

    transport.add_event_handler("on_client_connected", greet)
    transport.add_event_handler("on_client_disconnected", hang_up)
    return worker
