"""The crew's model: the deployment's (production) or a fake that calls nothing (tests, dry runs).

Both are CrewAI `BaseLLM`s, so the crew can't tell them apart; that's the seam (D34).
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from crewai import LLM
from crewai.llms.base_llm import BaseLLM
from pydantic import BaseModel, PrivateAttr

from postcall_models import CallSummary, CheckResult, FollowUpDraft, QAScore

CHARS_PER_TOKEN = 4


def production_llm(model: str, max_output_tokens: int, base_url: str | None = None) -> BaseLLM:
    """`model` is provider/model from the deployment (e.g. anthropic/claude-haiku-5-5).

    Building it calls nothing; the API key is read on the first request (ANTHROPIC_API_KEY).
    `base_url` is for tests, which point it at a local mock of the API.
    """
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
