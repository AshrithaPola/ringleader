"""Build a Pipecat pipeline (STT -> LLM -> TTS) from a deployment config.

Everything customer-specific comes from deployment.yaml; this module only maps it onto Pipecat.
"""

from collections.abc import Mapping

from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.frames.frames import TTSSpeakFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.services.anthropic.llm import AnthropicLLMService
from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService
from pipecat.services.deepgram.tts import DeepgramTTSService
from pipecat.transports.base_transport import BaseTransport

from voice_runtime.config import Deployment
from voice_runtime.tools import tools_for


class UnsupportedProviderError(ValueError):
    pass


def system_prompt(d: Deployment) -> str:
    prompt = d.agent.system_prompt.strip()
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
    d: Deployment, env: Mapping[str, str]
) -> tuple[DeepgramFluxSTTService, AnthropicLLMService, DeepgramTTSService]:
    p = d.providers
    # The schema allows other vendors; Phase 1 only wires the ones the demo uses.
    chosen = (p.stt.provider, p.llm.provider, p.tts.provider)
    if chosen != ("deepgram", "anthropic", "deepgram"):
        raise UnsupportedProviderError(f"stt/llm/tts {chosen} not supported yet")

    stt = DeepgramFluxSTTService(
        api_key=_require(env, "DEEPGRAM_API_KEY"),
        settings=DeepgramFluxSTTService.Settings(model=p.stt.model, keyterm=p.stt.keywords or []),
    )
    llm = AnthropicLLMService(
        api_key=_require(env, "ANTHROPIC_API_KEY"),
        settings=AnthropicLLMService.Settings(
            model=p.llm.model,
            system_instruction=system_prompt(d),
            temperature=p.llm.temperature,
            max_tokens=p.llm.max_output_tokens,
        ),
    )
    tts = DeepgramTTSService(
        api_key=_require(env, "DEEPGRAM_API_KEY"),
        settings=DeepgramTTSService.Settings(voice=p.tts.voice_id, speed=p.tts.speed),
    )
    return stt, llm, tts


def build_worker(transport: BaseTransport, d: Deployment, env: Mapping[str, str]) -> PipelineWorker:
    stt, llm, tts = build_services(d, env)
    tools = tools_for(d)
    context = LLMContext(tools=ToolsSchema(standard_tools=tools)) if tools else LLMContext()
    aggregators = LLMContextAggregatorPair(context)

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
    worker = PipelineWorker(pipeline, params=PipelineParams(enable_metrics=True))

    async def greet(_transport: BaseTransport, _client: object) -> None:
        await worker.queue_frames([TTSSpeakFrame(d.agent.greeting)])

    async def hang_up(_transport: BaseTransport, _client: object) -> None:
        await worker.cancel()

    transport.add_event_handler("on_client_connected", greet)
    transport.add_event_handler("on_client_disconnected", hang_up)
    return worker
