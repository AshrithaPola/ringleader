"""What a live eval run will cost, before it runs (--dry-run) and after (from usage), D33.

Prices are list prices, pay-as-you-go, copied on 2026-11-27. Check them before a big run:
- Claude: https://platform.claude.com/docs/en/about-claude/pricing (claude-haiku-5-5:
  $0.10 / $0.50 per million input / output tokens, prompts up to 100K tokens)
- Deepgram: https://deepgram.com/pricing (Flux English streaming $0.0065 per minute;
  Aura-2 $0.030 per 1,000 characters)

The estimate is deliberately rough and errs high: no prompt caching, every caller line answered
with a spoken reply and two LLM requests (a reply plus a tool or graph step), and Flux billed for
the whole call, silence included, because the caller's microphone streams the whole time.
"""

from dataclasses import dataclass, field
from typing import Any

from evals.audio import CONDITIONS, Condition
from evals.scenario import Scenario
from voice_runtime.compliance import opening
from voice_runtime.pipeline import system_prompt

PRICES_AS_OF = "2026-11-27"
LLM_PER_MTOK = {"claude-haiku-5-5": (0.10, 0.50)}  # model -> (input, output) USD per 1M tokens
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


@dataclass
class Cost:
    llm_input_tokens: int = 0
    llm_output_tokens: int = 0
    stt_seconds: float = 0.0
    agent_tts_chars: int = 0
    caller_tts_chars: int = 0
    llm_model: str = ""
    stt_model: str = ""
    tts_model: str = ""
    unpriced: list[str] = field(default_factory=list)

    @property
    def usd(self) -> dict[str, float]:
        llm_in, llm_out = LLM_PER_MTOK.get(self.llm_model, (0.0, 0.0))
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
    unpriced = [
        f"{kind} {model}"
        for kind, model, table in (
            ("llm", p.llm.model, LLM_PER_MTOK),
            ("stt", p.stt.model, STT_PER_MIN),
            ("tts", tts, TTS_PER_KCHAR),
        )
        if model not in table
    ]
    return p.llm.model, p.stt.model, tts, unpriced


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
    return "\n".join(rows + notes)
