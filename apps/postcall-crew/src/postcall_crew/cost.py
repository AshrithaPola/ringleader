"""What the crew costs per call: recorded after each run, estimated before any (D34).

Prices per million input / output tokens (keep in step with apps/evals/src/evals/cost.py):
- Groq, the default (D53): $0 on the free plan, which is rate-limited rather than billed. On the
  Developer plan (GROQ_PLAN=developer), list prices from https://console.groq.com/docs/models,
  copied on 2026-12-08: openai/gpt-oss-120b $0.33 / $0.71, openai/gpt-oss-20b $0.17 / $0.36.
- Claude: https://platform.claude.com/docs/en/about-claude/pricing, copied on 2026-11-27
  (claude-haiku-5-5: $0.10 / $0.50)

The dry run (`plan`) really runs the crew, with the fake LLM, on synthetic redacted calls of
three lengths, so input tokens are counted from the exact prompts CrewAI would send (characters
/ 4). Output tokens can't be counted without a model, so they come from OUTPUT_TOKENS, set high.
"""

import os
from datetime import UTC, datetime, timedelta
from typing import Any

PRICES_AS_OF = "2026-12-08"
# provider/model -> (input, output) USD per 1M tokens
LLM_PER_MTOK = {"anthropic/claude-haiku-5-5": (0.10, 0.50)}
GROQ_DEVELOPER_PER_MTOK = {"openai/gpt-oss-120b": (0.33, 0.71), "openai/gpt-oss-20b": (0.17, 0.36)}
# Groq's free plan, per model and per organization (https://console.groq.com/docs/rate-limits,
# 2026-12-08): requests and tokens per minute and per day. Shared with live calls on the same
# model, so the crew's share is what live calls leave (keep in step with evals.cost).
GROQ_FREE_LIMITS = {
    "openai/gpt-oss-120b": {"rpm": 30, "rpd": 1_000, "tpm": 8_000, "tpd": 200_000},
    "openai/gpt-oss-20b": {"rpm": 30, "rpd": 1_000, "tpm": 8_000, "tpd": 200_000},
    "qwen/qwen3.8-27b": {"rpm": 30, "rpd": 1_000, "tpm": 8_000, "tpd": 200_000},
}

# Per crew step, generous: a summary, one line of evidence per check, a short message.
OUTPUT_TOKENS = {"summary": 250, "qa_base": 60, "qa_per_check": 70, "followup": 250}
SIZES = {"short": 8, "typical": 16, "long": 32}  # turns per call
CALLER_CHARS, AGENT_CHARS = 70, 160  # per turn, after redaction


def groq_plan() -> str:
    """free (the default: $0, rate-limited) or developer (billed at list prices)."""
    return os.environ.get("GROQ_PLAN", "free").strip().lower() or "free"


def price(model: str) -> tuple[float, float] | None:
    """`model` is provider/model, as the deployment names it (e.g. groq/openai/gpt-oss-120b)."""
    provider, _, name = model.partition("/")
    if provider == "groq" and name in GROQ_DEVELOPER_PER_MTOK:
        return (0.0, 0.0) if groq_plan() == "free" else GROQ_DEVELOPER_PER_MTOK[name]
    return LLM_PER_MTOK.get(model)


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
    throughput: list[str] = []
    typical_tokens, typical_requests = 1, 1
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
                typical_tokens = max(1, result.usage.input_tokens + out)
                typical_requests = max(1, result.usage.requests)
            rows.append(
                f"| {inp.customer_id} | {size} | {turns} | {result.usage.requests} | "
                f"{result.usage.input_tokens:,} / {out:,} | ${cost:.5f} | ${cost * 1000:.2f} |"
            )
        if calls_per_day:
            daily.append(f"{d['customer']['id']} ${typical * calls_per_day * 30:.2f}")
        limits = free_limits(inp.llm_model)
        if limits:
            per_call = typical_tokens
            throughput.append(
                f"{inp.customer_id}: ~{per_call:,} tokens and {typical_requests} requests per "
                f"typical call, so at most ~{limits['tpm'] // per_call} calls a minute and "
                f"~{min(limits['tpd'] // per_call, limits['rpd'] // typical_requests)} a day on "
                f"the free plan, before live calls take their share"
            )
    notes = [
        "",
        f"Prices as of {PRICES_AS_OF} (apps/postcall-crew/src/postcall_crew/cost.py); Groq "
        f"on the {groq_plan()} plan"
        + (" ($0, rate-limited)" if groq_plan() == "free" else "")
        + ". "
        "Input tokens counted from the real prompts (characters / 4); output tokens estimated "
        "high; no prompt caching assumed.",
        "Nothing was called: the crew ran on the fake LLM.",
    ]
    if daily:
        notes.insert(2, f"30 days at {calls_per_day} typical calls a day: " + ", ".join(daily))
    if throughput:
        notes += ["Groq free-plan limits (rate, not money; the SDK and Temporal retry a 429):"]
        notes += [f"- {t}." for t in throughput]
    if unpriced:
        notes.append(f"No price on file for: {', '.join(sorted(unpriced))} (counted as $0).")
    return "\n".join(rows + notes)


def free_limits(model: str) -> dict[str, int] | None:
    """The free plan's limits for a groq/... model on the free plan; None otherwise."""
    provider, _, name = model.partition("/")
    if provider != "groq" or groq_plan() != "free":
        return None
    return GROQ_FREE_LIMITS.get(name)
