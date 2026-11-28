import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.services.anthropic.llm import AnthropicLLMService
from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService
from pipecat.services.deepgram.tts import DeepgramTTSService
from pipecat.transports.base_transport import BaseTransport

from voice_runtime.config import Deployment, load_deployment
from voice_runtime.config.models import Faq
from voice_runtime.pipeline import (
    UnsupportedProviderError,
    build_services,
    build_worker,
    confirmation_rules,
    system_prompt,
    without_fallback,
)

CLINIC = Path(__file__).parents[3] / "deployments" / "clinic-demo" / "deployment.yaml"
KEYS = {"DEEPGRAM_API_KEY": "dg-test", "ANTHROPIC_API_KEY": "sk-test"}
# Friday evening, after the clinic closes
NOW = datetime(2026, 10, 30, 19, 45, tzinfo=ZoneInfo("America/New_York"))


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
    """The clinic on its primary LLM; the fallback has its own tests (test_llm_failover.py)."""
    return without_fallback(load_deployment(CLINIC))


def test_services_come_from_config(clinic: Deployment) -> None:
    stt, llm, tts = build_services(clinic, KEYS, now=NOW)
    assert isinstance(stt, DeepgramFluxSTTService)
    assert stt._settings.model == "flux-general-en"
    assert stt._settings.keyterm == clinic.providers.stt.keywords
    assert isinstance(llm, AnthropicLLMService)
    assert llm._settings.model == "claude-haiku-5-5"
    assert llm._settings.max_tokens == 200
    assert llm._settings.effort == clinic.providers.llm.effort
    assert llm._settings.system_instruction == system_prompt(clinic, NOW)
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


@pytest.mark.parametrize("effort", [None, "low", "medium"])
def test_llm_request_never_thinks(clinic: Deployment, effort: str | None) -> None:
    # Thinking can use up max_tokens and end the reply with no text (silent dead air).
    # Pipecat disables it by default only while effort is unset, so check every effort.
    llm_cfg = clinic.providers.llm.model_copy(update={"effort": effort})
    d = clinic.model_copy(
        update={"providers": clinic.providers.model_copy(update={"llm": llm_cfg})}
    )
    _, llm, _ = build_services(d, KEYS)
    sent: dict[str, Any] = {}

    async def capture(**kwargs: Any) -> None:
        sent.update(kwargs)
        raise RuntimeError("captured")

    llm._client.beta.messages.create = capture  # type: ignore[method-assign]
    asyncio.run(llm._process_context(LLMContext(messages=[{"role": "user", "content": "Hi"}])))
    assert sent["thinking"] == {"type": "disabled"}
    assert sent.get("output_config", {}).get("effort") == effort


def test_prompt_includes_persona_and_points_to_the_knowledge_docs(clinic: Deployment) -> None:
    prompt = system_prompt(clinic, NOW)
    assert prompt.startswith("You are Ava")
    # The FAQs moved to knowledge docs (D40): retrieved per question, not pasted into the prompt.
    assert "410 Maple Grove Avenue" not in prompt
    assert "call search_knowledge" in prompt


def test_inline_faqs_still_go_in_the_prompt(clinic: Deployment) -> None:
    d = clinic.model_copy(deep=True)
    assert d.knowledge
    d.knowledge.faqs = [Faq(question="Is there parking?", answer="Yes, behind the building.")]
    assert "Q: Is there parking?\nA: Yes, behind the building." in system_prompt(d, NOW)


def test_prompt_answers_hours_and_open_now(clinic: Deployment) -> None:
    prompt = system_prompt(clinic, NOW)
    assert "Wednesday: 8:00 AM to 7:00 PM" in prompt
    assert "Sunday: closed" in prompt
    assert "Friday, October 30th, 2026, 7:45 PM local time (America/New_York)" in prompt
    assert "closed right now" in prompt


def test_prompt_confirmation_rules_follow_config(clinic: Deployment) -> None:
    prompt = system_prompt(clinic, NOW)
    assert "spell their full name letter by letter" in prompt
    assert "read back the full name, date of birth and requested day and time" in prompt

    off = clinic.model_copy(
        update={
            "confirmation": clinic.confirmation.model_copy(
                update={"spell_fields": [], "read_back_fields": []}
            )
        }
    )
    assert confirmation_rules(off) == ""
    assert "Getting details right" not in system_prompt(off, NOW)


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


def test_flux_lag_finds_when_audio_was_sent(clinic: Deployment) -> None:
    stt, _, _ = build_services(clinic, KEYS, now=NOW)
    stt._sent.extend([(0.02, 100.0), (0.04, 100.02), (0.06, 100.04)])  # (audio s, monotonic)
    assert stt._sent_at(0.03) == 100.02  # the chunk that carried audio second 0.03
    assert stt._sent_at(0.07) is None  # Flux can't be ahead of what we sent
