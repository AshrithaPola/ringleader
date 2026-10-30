import asyncio
from pathlib import Path
from typing import Any

import pytest
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.services.anthropic.llm import AnthropicLLMService
from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService
from pipecat.services.deepgram.tts import DeepgramTTSService
from pipecat.transports.base_transport import BaseTransport

from voice_runtime.config import Deployment, load_deployment
from voice_runtime.pipeline import (
    UnsupportedProviderError,
    build_services,
    build_worker,
    system_prompt,
)
from voice_runtime.tools import tools_for

CLINIC = Path(__file__).parents[3] / "deployments" / "clinic-demo" / "deployment.yaml"
KEYS = {"DEEPGRAM_API_KEY": "dg-test", "ANTHROPIC_API_KEY": "sk-test"}


class FakeTransport(BaseTransport):
    def __init__(self) -> None:
        super().__init__()
        self._in, self._out = FrameProcessor(), FrameProcessor()
        self._register_event_handler("on_client_connected")
        self._register_event_handler("on_client_disconnected")

    def input(self) -> FrameProcessor:
        return self._in

    def output(self) -> FrameProcessor:
        return self._out


@pytest.fixture
def clinic() -> Deployment:
    return load_deployment(CLINIC)


def test_services_come_from_config(clinic: Deployment) -> None:
    stt, llm, tts = build_services(clinic, KEYS)
    assert isinstance(stt, DeepgramFluxSTTService)
    assert stt._settings.model == "flux-general-en"
    assert stt._settings.keyterm == clinic.providers.stt.keywords
    assert isinstance(llm, AnthropicLLMService)
    assert llm._settings.model == "claude-haiku-5-5"
    assert llm._settings.max_tokens == 200
    assert llm._settings.system_instruction == system_prompt(clinic)
    assert isinstance(tts, DeepgramTTSService)
    assert tts._settings.voice == "aura-2-thalia-en"


def test_llm_request_has_no_sampling_params(clinic: Deployment) -> None:
    # Claude 5-family models 400 on temperature/top_p/top_k ("`temperature` is deprecated
    # for this model"). Capture the real request body Pipecat builds, without the network.
    _, llm, _ = build_services(clinic, KEYS)
    sent: dict[str, Any] = {}

    async def capture(**kwargs: Any) -> None:
        sent.update(kwargs)
        raise RuntimeError("captured")

    llm._client.beta.messages.create = capture  # type: ignore[method-assign]
    context = LLMContext(messages=[{"role": "user", "content": "Where are you located?"}])
    asyncio.run(llm._process_context(context))

    assert sent["model"] == "claude-haiku-5-5"
    body = {**sent, **sent.get("extra_body", {})}
    assert not {"temperature", "top_p", "top_k"} & body.keys()


def test_prompt_includes_persona_and_faqs(clinic: Deployment) -> None:
    prompt = system_prompt(clinic)
    assert prompt.startswith("You are Ava")
    assert "410 Maple Grove Avenue" in prompt


def test_booking_stub_registered_only_when_booking_enabled(clinic: Deployment) -> None:
    assert [t.name for t in tools_for(clinic)] == ["record_appointment_request"]
    no_booking = clinic.model_copy(
        update={"tools": clinic.tools.model_copy(update={"enabled": ["escalate_to_human"]})}
    )
    assert tools_for(no_booking) == []


def test_build_worker(clinic: Deployment) -> None:
    assert build_worker(FakeTransport(), clinic, KEYS) is not None


def test_missing_key_is_named(clinic: Deployment) -> None:
    with pytest.raises(KeyError, match="ANTHROPIC_API_KEY"):
        build_services(clinic, {"DEEPGRAM_API_KEY": "x"})


def test_unwired_provider_rejected(clinic: Deployment) -> None:
    tts = clinic.providers.tts.model_copy(update={"provider": "cartesia"})
    other = clinic.model_copy(
        update={"providers": clinic.providers.model_copy(update={"tts": tts})}
    )
    with pytest.raises(UnsupportedProviderError):
        build_services(other, KEYS)
