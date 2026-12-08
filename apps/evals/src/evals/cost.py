"""What a live eval run will cost, before it runs (--dry-run) and after (from usage), D33.

Prices are list prices, pay-as-you-go. Check them before a big run:
- Groq, the default LLM (D53): $0 on the free plan, which is rate-limited instead (see
  evals.ratelimit; the plan below checks a run against its limits). On the Developer plan
  (GROQ_PLAN=developer), https://console.groq.com/docs/models, copied on 2026-12-08:
  openai/gpt-oss-120b $0.33 / $0.71, openai/gpt-oss-20b $0.17 / $0.36 per million input / output
- Claude, by config: https://platform.claude.com/docs/en/about-claude/pricing, copied on
  2026-11-27 (claude-haiku-5-5: $0.10 / $0.50 per million input / output tokens)
- Deepgram: https://deepgram.com/pricing (Flux English streaming $0.0065 per minute;
  Aura-2 $0.030 per 1,000 characters)

The estimate is deliberately rough and errs high: no prompt caching, every caller line answered
with a spoken reply and two LLM requests (a reply plus a tool or graph step), and Flux billed for
the whole call, silence included, because the caller's microphone streams the whole time.
"""

import os
from dataclasses import dataclass, field
from typing import Any

from evals.audio import CONDITIONS, Condition
from evals.ratelimit import WINDOW_S, limits_for
from evals.scenario import Scenario
from voice_runtime.compliance import opening
from voice_runtime.pipeline import system_prompt

PRICES_AS_OF = "2026-12-08"
# provider/model -> (input, output) USD per 1M tokens
LLM_PER_MTOK = {"anthropic/claude-haiku-5-5": (0.10, 0.50)}
GROQ_DEVELOPER_PER_MTOK = {"openai/gpt-oss-120b": (0.33, 0.71), "openai/gpt-oss-20b": (0.17, 0.36)}
STT_PER_MIN = {"flux-general-en": 0.0065}  # USD per streamed minute
TTS_PER_KCHAR = {"aura-2": 0.030}  # USD per 1,000 characters (agent and synthesized caller)

# Heuristics for the estimate (tuned once real runs exist: compare with `actual`).
CHARS_PER_TOKEN = 4
CHARS_PER_SPOKEN_SECOND = 15
AGENT_REPLY_CHARS = 150
LLM_CALLS_PER_TURN = 2
TOOLS_AND_TASK_TOKENS = 700  # the node's task, its tool schemas and the global escalate tool
OUTPUT_TOKENS_PER_CALL = 60
GAP_PER_TURN_S = 2.0


def groq_plan() -> str:
    """free (the default: $0, rate-limited) or developer (billed at list prices)."""
    return os.environ.get("GROQ_PLAN", "free").strip().lower() or "free"


def llm_price(model: str) -> tuple[float, float] | None:
    """`model` is provider/model, e.g. groq/openai/gpt-oss-120b."""
    provider, _, name = model.partition("/")
    if provider == "groq" and name in GROQ_DEVELOPER_PER_MTOK:
        return (0.0, 0.0) if groq_plan() == "free" else GROQ_DEVELOPER_PER_MTOK[name]
    return LLM_PER_MTOK.get(model)


@dataclass
class Cost:
    llm_input_tokens: int = 0
    llm_output_tokens: int = 0
    stt_seconds: float = 0.0
    agent_tts_chars: int = 0
    caller_tts_chars: int = 0
    llm_model: str = ""  # provider/model
    stt_model: str = ""
    tts_model: str = ""
    unpriced: list[str] = field(default_factory=list)

    @property
    def usd(self) -> dict[str, float]:
        llm_in, llm_out = llm_price(self.llm_model) or (0.0, 0.0)
        tts = TTS_PER_KCHAR.get(self.tts_model, 0.0)
        return {
            "llm": (self.llm_input_tokens * llm_in + self.llm_output_tokens * llm_out) / 1e6,
            "stt": self.stt_seconds / 60 * STT_PER_MIN.get(self.stt_model, 0.0),
            "tts": self.agent_tts_chars / 1000 * tts,
            "caller_voice": self.caller_tts_chars / 1000 * TTS_PER_KCHAR["aura-2"],
        }

    @property
    def total_usd(self) -> float:
        return sum(self.usd.values())


def _models(s: Scenario) -> tuple[str, str, str, list[str]]:
    p = s.deployment.providers
    model = p.tts.model or ""
    tts = "aura-2" if model.startswith("aura-2") else model
    llm = f"{p.llm.provider}/{p.llm.model}"
    unpriced = [f"llm {llm}"] if llm_price(llm) is None else []
    unpriced += [
        f"{kind} {model}"
        for kind, model, table in (("stt", p.stt.model, STT_PER_MIN), ("tts", tts, TTS_PER_KCHAR))
        if model not in table
    ]
    return llm, p.stt.model, tts, unpriced


def estimate(s: Scenario) -> Cost:
    """One run of one scenario."""
    llm, stt, tts, unpriced = _models(s)
    lines = [str(next(iter(step.values()))) for step in s.caller]
    caller_chars = sum(len(t) for t in lines)
    greeting = len(opening(s.deployment))  # with the disclosures (D45)
    agent_chars = greeting + AGENT_REPLY_CHARS * len(lines)
    base = len(system_prompt(s.deployment, s.clock)) // CHARS_PER_TOKEN + TOOLS_AND_TASK_TOKENS
    history = greeting // CHARS_PER_TOKEN
    input_tokens = 0
    for text in lines:
        history += len(text) // CHARS_PER_TOKEN
        for call in range(LLM_CALLS_PER_TURN):
            input_tokens += base + history + call * OUTPUT_TOKENS_PER_CALL
        history += AGENT_REPLY_CHARS // CHARS_PER_TOKEN + OUTPUT_TOKENS_PER_CALL
    spoken_s = (agent_chars + caller_chars) / CHARS_PER_SPOKEN_SECOND
    return Cost(
        llm_input_tokens=input_tokens,
        llm_output_tokens=OUTPUT_TOKENS_PER_CALL * LLM_CALLS_PER_TURN * len(lines),
        stt_seconds=spoken_s + GAP_PER_TURN_S * (len(lines) + 1),
        agent_tts_chars=agent_chars,
        caller_tts_chars=caller_chars,
        llm_model=llm,
        stt_model=stt,
        tts_model=tts,
        unpriced=unpriced,
    )


def actual(s: Scenario, usage: dict[str, Any]) -> Cost:
    """From what a live run reported (Pipecat usage metrics, plus the caller's synthesized text)."""
    llm, stt, tts, unpriced = _models(s)
    return Cost(
        llm_input_tokens=int(usage.get("llm_input_tokens", 0)),
        llm_output_tokens=int(usage.get("llm_output_tokens", 0)),
        stt_seconds=float(usage.get("stt_seconds", 0.0)),
        agent_tts_chars=int(usage.get("agent_tts_chars", 0)),
        caller_tts_chars=int(usage.get("caller_tts_chars", 0)),
        llm_model=llm,
        stt_model=stt,
        tts_model=tts,
        unpriced=unpriced,
    )


def _expects(s: Scenario) -> str:
    outcome = s.expect.get("outcome") or {}
    parts = [f"{k} {v}" for k, v in outcome.items()]
    escalation = s.expect.get("escalation", "none")
    if escalation != "none":
        parts.append(f"escalation {escalation.get('reason')}")
    return ", ".join(parts) or "-"


def plan(scenarios: list[Scenario], runs: int, conditions: list[Condition] | None = None) -> str:
    """The dry-run report: what each scenario will do and roughly what it will cost.
    Each audio condition (evals.audio) is a full run of every scenario."""
    conditions = conditions or [CONDITIONS["clean"]]
    runs_each = runs
    runs = runs * len(conditions)
    rows = [
        "| scenario | expects | caller lines | est. call | LLM tokens in / out "
        "| agent TTS chars | caller voice chars | est. USD per run |",
        "|---|---|---|---|---|---|---|---|",
    ]
    total = 0.0
    unpriced: set[str] = set()
    for s in scenarios:
        c = estimate(s)
        unpriced.update(c.unpriced)
        total += c.total_usd * runs
        rows.append(
            f"| {s.name} | {_expects(s)} | {len(s.caller)} | {c.stt_seconds:.0f} s | "
            f"{c.llm_input_tokens:,} / {c.llm_output_tokens:,} | {c.agent_tts_chars:,} | "
            f"{c.caller_tts_chars:,} | ${c.total_usd:.4f} |"
        )
    notes_limits = free_plan_check(scenarios, runs)
    first = scenarios[0].deployment.providers if scenarios else None
    notes = [
        "",
        f"{len(scenarios)} scenarios x {runs_each} run(s) x {len(conditions)} audio "
        f"condition(s): estimated total ${total:.2f} "
        f"(list prices as of {PRICES_AS_OF}; see apps/evals/src/evals/cost.py).",
        "Live: the real LLM, Flux STT and Aura TTS, with the caller's lines synthesized by "
        "Deepgram (aura-2-apollo-en). Simulated: the tool gateway (SimGateway), transfers, the "
        "phone network.",
        "Audio conditions: " + "; ".join(f"{c.name} ({c.description}, voice {c.voice})"
                                         for c in conditions) + ".",
        "Nothing was called: this was a dry run.",
    ]  # fmt: skip
    if first:
        notes.insert(2, f"Models: {first.llm.model}, {first.stt.model}, {first.tts.model}.")
    if unpriced:
        notes.append(f"No price on file for: {', '.join(sorted(unpriced))} (counted as $0).")
    return "\n".join(rows + notes + notes_limits)


def requests_per_run(s: Scenario) -> int:
    return LLM_CALLS_PER_TURN * len(s.caller)


def free_plan_check(scenarios: list[Scenario], runs: int) -> list[str]:
    """What Groq's free plan allows for this run (D53): the day's tokens and requests, and
    which calls ask for more tokens a minute than the plan gives (they get throttled mid-call,
    so their latency is reported, not gated). Empty unless the primary LLM is on that plan."""
    out: list[str] = []
    by_model: dict[str, list[Scenario]] = {}
    for s in scenarios:
        p = s.deployment.providers.llm
        if limits_for(p.provider, p.model, groq_plan()):
            by_model.setdefault(p.model, []).append(s)
    for model, group in by_model.items():
        limits = limits_for("groq", model, "free")
        assert limits
        tokens = sum(estimate(s).llm_input_tokens + estimate(s).llm_output_tokens for s in group)
        requests = sum(requests_per_run(s) for s in group)
        tokens, requests = tokens * runs, requests * runs
        throttled = []
        minutes = 0.0
        for s in group:
            c = estimate(s)
            call_min = max(c.stt_seconds / 60, 1 / 60)
            need = (c.llm_input_tokens + c.llm_output_tokens) / limits.tpm
            minutes += max(call_min, need) + WINDOW_S / 60  # the call, then pacing
            if need > call_min:
                throttled.append(s.name)
        out += [
            "",
            f"Groq free plan, {model} (limits per minute {limits.rpm} requests / "
            f"{limits.tpm:,} tokens, per day {limits.rpd:,} / {limits.tpd:,}; "
            "shared with anything else on this key):",
            f"- this run: ~{tokens:,} tokens and ~{requests:,} requests "
            f"({100 * tokens / (limits.tpd or 1):.0f}% and {100 * requests / (limits.rpd or 1):.0f}% "
            f"of a day's), about {minutes * runs:.0f} minutes with pacing between calls.",
        ]
        if (limits.tpd and tokens > limits.tpd) or (limits.rpd and requests > limits.rpd):
            out.append("- MORE THAN A DAY'S LIMIT: use --sample N, fewer --runs, or a subset "
                       "(--scenario), or split the run across days.")  # fmt: skip
        if throttled:
            out.append(f"- {len(throttled)} of {len(group)} calls need more than "
                       f"{limits.tpm:,} tokens a minute and will be throttled mid-call "
                       "(latency reported, not gated): " + ", ".join(throttled[:5])
                       + (" ..." if len(throttled) > 5 else ""))  # fmt: skip
    return out
