"""What the crew costs per call: recorded after each run, estimated before any (D34).

Prices are list prices, pay-as-you-go, copied on 2026-11-27 (keep in step with
apps/evals/src/evals/cost.py; a test in the main workspace compares them):
- Claude: https://platform.claude.com/docs/en/about-claude/pricing (claude-haiku-5-5:
  $0.10 / $0.50 per million input / output tokens)

The dry run (`plan`) really runs the crew, with the fake LLM, on synthetic redacted calls of
three lengths, so input tokens are counted from the exact prompts CrewAI would send (characters
/ 4). Output tokens can't be counted without a model, so they come from OUTPUT_TOKENS, set high.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

PRICES_AS_OF = "2026-11-27"
LLM_PER_MTOK = {"claude-haiku-5-5": (0.10, 0.50)}  # model -> (input, output) USD per 1M tokens

# Per crew step, generous: a summary, one line of evidence per check, a short message.
OUTPUT_TOKENS = {"summary": 250, "qa_base": 60, "qa_per_check": 70, "followup": 250}
SIZES = {"short": 8, "typical": 16, "long": 32}  # turns per call
CALLER_CHARS, AGENT_CHARS = 70, 160  # per turn, after redaction


def price(model: str) -> tuple[float, float] | None:
    return LLM_PER_MTOK.get(model.rsplit("/", 1)[-1])


def usd(model: str, input_tokens: int, output_tokens: int) -> float:
    """0.0 for a model with no price on file (the plan says so rather than guessing)."""
    p = price(model)
    if p is None:
        return 0.0
    return round((input_tokens * p[0] + output_tokens * p[1]) / 1e6, 6)


def synthetic_call(turns: int) -> tuple[list[Any], list[Any]]:
    from postcall_models import ToolEvent, Turn

    start = datetime(2026, 1, 5, 15, 0, tzinfo=UTC)
    out = [
        Turn(
            seq=i,
            role="agent" if i % 2 == 0 else "caller",
            text=("a" * AGENT_CHARS) if i % 2 == 0 else ("c" * CALLER_CHARS),
        )
        for i in range(turns)
    ]
    events = [
        ToolEvent(tool=f"tool_{i}", outcome="ok", at=start + timedelta(seconds=20 * i))
        for i in range(max(1, turns // 4))
    ]
    return out, events


def plan(deployments: list[dict[str, Any]], calls_per_day: int = 0) -> str:
    """The dry-run table. Calls nothing: the crew runs on the fake LLM."""
    from postcall_crew.crew import run
    from postcall_crew.llms import FakeLLM
    from postcall_models import CrewInput

    rows = [
        "| customer | call | turns | LLM requests | tokens in / out | est. USD per call "
        "| est. USD per 1,000 calls |",
        "|---|---|---|---|---|---|---|",
    ]
    unpriced: set[str] = set()
    daily: list[str] = []
    for d in deployments:
        typical = 0.0
        for size, turns in SIZES.items():
            t, e = synthetic_call(turns)
            inp = CrewInput.from_deployment(d, f"dry-run-{size}", t, e)
            result = run(inp, FakeLLM())
            out = (
                OUTPUT_TOKENS["summary"] + OUTPUT_TOKENS["followup"] + OUTPUT_TOKENS["qa_base"]
                + OUTPUT_TOKENS["qa_per_check"] * len(inp.checklist)
            )  # fmt: skip
            cost = usd(inp.llm_model, result.usage.input_tokens, out)
            if price(inp.llm_model) is None:
                unpriced.add(inp.llm_model)
            if size == "typical":
                typical = cost
            rows.append(
                f"| {inp.customer_id} | {size} | {turns} | {result.usage.requests} | "
                f"{result.usage.input_tokens:,} / {out:,} | ${cost:.5f} | ${cost * 1000:.2f} |"
            )
        if calls_per_day:
            daily.append(f"{d['customer']['id']} ${typical * calls_per_day * 30:.2f}")
    notes = [
        "",
        f"List prices as of {PRICES_AS_OF} (apps/postcall-crew/src/postcall_crew/cost.py). "
        "Input tokens counted from the real prompts (characters / 4); output tokens estimated "
        "high; no prompt caching assumed.",
        "Nothing was called: the crew ran on the fake LLM.",
    ]
    if daily:
        notes.insert(2, f"30 days at {calls_per_day} typical calls a day: " + ", ".join(daily))
    if unpriced:
        notes.append(f"No price on file for: {', '.join(sorted(unpriced))} (counted as $0).")
    return "\n".join(rows + notes)
