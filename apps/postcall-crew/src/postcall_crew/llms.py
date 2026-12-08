"""The crew's model: the deployment's (production) or a fake that calls nothing (tests, dry runs).

Both are CrewAI `BaseLLM`s, so the crew can't tell them apart; that's the seam (D34).
"""

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from crewai import LLM
from crewai.llms.base_llm import BaseLLM, MissingAPIKeyError
from crewai.llms.providers.openai.completion import OpenAICompletion
from pydantic import BaseModel, PrivateAttr

from postcall_models import CallSummary, CheckResult, FollowUpDraft, QAScore

CHARS_PER_TOKEN = 4


GROQ_BASE_URL = "https://api.groq.com/openai/v1"


class GroqCompletion(OpenAICompletion):
    """Groq through CrewAI's native OpenAI client (D53). CrewAI has no native Groq provider and
    the crew's environment has no LiteLLM; Groq's API is OpenAI-compatible, structured output
    included (strict json_schema on gpt-oss). The key is Groq's own, read on the first request,
    and never falls back to OPENAI_API_KEY: an OpenAI key must not be sent to Groq."""

    def _get_client_params(self) -> dict[str, Any]:
        if not self.api_key:
            key = os.environ.get("GROQ_API_KEY", "").strip()
            if not key:
                raise MissingAPIKeyError("GROQ_API_KEY", self.model)
            self.api_key = key
        return super()._get_client_params()


def production_llm(model: str, max_output_tokens: int, base_url: str | None = None) -> BaseLLM:
    """`model` is provider/model from the deployment: groq/openai/gpt-oss-120b (the default,
    D53) or anthropic/claude-haiku-5-5.

    Building it calls nothing; the API key is read on the first request (GROQ_API_KEY or
    ANTHROPIC_API_KEY). `base_url` is for tests, which point it at a local mock of the API.
    """
    provider, _, name = model.partition("/")
    if provider == "groq":
        return GroqCompletion(
            model=name,  # Groq's own id, e.g. openai/gpt-oss-120b
            provider="groq",
            base_url=base_url or GROQ_BASE_URL,
            max_completion_tokens=max_output_tokens,
            temperature=0,
            # Written reports, not speech: a little more thought than a live reply gets.
            reasoning_effort="medium",
            # The SDK waits out a 429 (retry-after); Temporal retries the activity after that.
            max_retries=3,
        )
    if provider != "anthropic":
        raise ValueError(f"post_call.llm provider {provider!r} is not supported")
    if base_url:
        return LLM(model=model, max_tokens=max_output_tokens, temperature=0, base_url=base_url)
    return LLM(model=model, max_tokens=max_output_tokens, temperature=0)


@dataclass
class Seen:
    role: str
    prompt: str
    response_model: type[BaseModel] | None


def _text(messages: str | list[Any]) -> str:
    if isinstance(messages, str):
        return messages
    return "\n".join(str(m.get("content", "")) for m in messages if isinstance(m, dict))


def _block(prompt: str, tag: str) -> str:
    found = re.search(rf"<{tag}>\n?(.*?)</{tag}>", prompt, re.S)
    return found.group(1) if found else ""


def canned(role: str, prompt: str, response_model: type[BaseModel] | None) -> BaseModel:
    """A plausible, valid answer read off the prompt alone: every check passes, the follow-up
    uses the configured channel. Enough to run the whole crew for any deployment, keyless."""
    if response_model is QAScore:
        ids = re.findall(r"^- ([a-z][a-z0-9_]*): ", _block(prompt, "checklist"), re.M)
        return QAScore(checks=[CheckResult(id=i, result="pass", evidence="fake LLM") for i in ids])
    if response_model is FollowUpDraft:
        channel = _block(prompt, "channel").strip() or "sms"
        return FollowUpDraft(
            channel="email" if channel == "email" else "sms",
            subject="Your call with us" if channel == "email" else None,
            body="Thanks for calling. This is a fake-LLM draft.",
        )
    return CallSummary(
        intent="fake intent",
        outcome="fake outcome",
        resolved=True,
        escalation_reason=None,
        sentiment="neutral",
        summary="A fake-LLM summary.",
    )


Answer = Callable[[str, str, type[BaseModel] | None], BaseModel]


class FakeLLM(BaseLLM):
    """Calls nothing. Records every prompt, answers with `answer` (default: `canned`), and
    counts usage as characters / 4 so cost recording runs exactly as it will with a real model.
    """

    usage_source: str = "estimate"
    _answer: Answer = PrivateAttr()
    _seen: list[Seen] = PrivateAttr(default_factory=list)

    def __init__(self, answer: Answer | None = None, **data: Any) -> None:
        super().__init__(model=data.pop("model", "fake"), **data)
        self._answer = answer or canned

    @property
    def seen(self) -> list[Seen]:
        return self._seen

    def call(
        self,
        messages: str | list[Any],
        tools: list[dict[str, Any]] | None = None,
        callbacks: list[Any] | None = None,
        available_functions: dict[str, Any] | None = None,
        from_task: Any | None = None,
        from_agent: Any | None = None,
        response_model: type[BaseModel] | None = None,
    ) -> str | Any:
        prompt = _text(messages)
        role = str(getattr(from_agent, "role", ""))
        self._seen.append(Seen(role, prompt, response_model))
        out = self._answer(role, prompt, response_model)
        if response_model is not None:
            out = response_model.model_validate(out.model_dump())
        body = out.model_dump_json()
        self._track_token_usage_internal(
            {
                "prompt_tokens": len(prompt) // CHARS_PER_TOKEN,
                "completion_tokens": len(body) // CHARS_PER_TOKEN,
                "total_tokens": (len(prompt) + len(body)) // CHARS_PER_TOKEN,
            }
        )
        return (
            out if response_model is not None else f"Final Answer: {json.dumps(out.model_dump())}"
        )

    def get_input_tokens_count(
        self,
        messages: str | list[Any],
        tools: list[dict[str, Any]] | None = None,
        response_model: type[BaseModel] | None = None,
    ) -> int:
        return -(-len(_text(messages)) // CHARS_PER_TOKEN)  # same rule, without the warning

    def supports_function_calling(self) -> bool:
        return False

    def get_context_window_size(self) -> int:
        return 200_000
