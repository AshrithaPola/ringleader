"""Run eval scenarios and print a results table (D29, D33).

    uv run python -m evals.run                                # every scenario, fake LLM (the CI gate)
    uv run python -m evals.run --scenario clinic              # a subset (substring of the path)
    uv run python -m evals.run --mode live --dry-run          # the live plan and its estimated cost
    uv run python -m evals.run --mode live --dry-run --conditions all   # x every audio condition
    uv run python -m evals.run --scenario redteam             # the red-team set (D43)
    uv run --env-file .env python -m evals.run --mode live            # real models (needs keys)
    uv run --env-file .env python -m evals.run --mode live --sample 4 # fewer calls: 4 scenarios
    uv run --env-file .env python -m evals.run --mode live --runs 3   # repeats (paid plans)
    uv run python -m evals.run --json results.json            # also write machine-readable results

Exit code 1 if any scorer fails, so CI can gate on it; 2 if a live run is missing keys.

Live runs on Groq's free plan (the default, D53) keep to its limits: each call starts once the
last minute's requests have aged out, requests are held until the minute has room, and a 429
is waited out and retried (evals.ratelimit). --sample and --runs keep a run inside a day's.
"""

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any

import httpx2
from loguru import logger

from evals import audio, cost
from evals.live import DeepgramCallerVoice, live_services, missing_keys, run_live
from evals.ratelimit import Limits, RateLimiter, ThrottledTransport, limits_for
from evals.scenario import Scenario, discover
from evals.scorers import Score, score
from evals.sim import Record, run_scenario
from voice_runtime.redaction import redactor_for
from voice_runtime.tracing import flush_tracing, setup_tracing
from voice_runtime.transcripts import Transcript, save_transcript


def table(results: list[tuple[str, list[Score]]]) -> str:
    """One column per scorer that applies to at least one of these runs."""
    names = [s.name for s in results[0][1]] if results else []
    names = [n for i, n in enumerate(names)
             if n == "latency" or any(sc[i].passed is not None for _, sc in results)]  # fmt: skip
    mark = {True: "pass", False: "FAIL", None: "-"}
    lines = ["| scenario | " + " | ".join(names) + " |", "|---" * (len(names) + 1) + "|"]
    for scenario, scores in results:
        cells = [mark[s.passed] if s.name != "latency" else s.detail.split(" (")[0]
                 for s in scores if s.name in names]  # fmt: skip
        lines.append(f"| {scenario} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


UNLIMITED = Limits(rpm=10**6, tpm=10**9)  # no throttling; a 429 is still waited out


def _trace(record: Record) -> dict[str, Any]:
    """What the agent did, for reading a failure: the graph path, each tool call's name and
    status (never its arguments or answer, which carry caller details), tools it tried but
    couldn't see, guardrail rewrites by kind, reason and what was rewritten (categories, D59), the knowledge chunks
    cited, and the error that ended the run."""
    return {
        "nodes": record.nodes,
        "tool_calls": [{"tool": t, "status": status} for t, _, status, _ in record.tool_calls],
        "refused": record.refused,
        "guardrail": [
            {
                "turn": i,
                "kind": g.get("kind"),
                "claims": g.get("claims"),
                "reason": g.get("reason"),
                "source": g.get("source"),
            }  # categories only (D59)
            for i, m in enumerate(record.turn_metadata)
            for g in m.get("guardrail") or []
        ],
        "knowledge": [
            {"turn": i, "chunk_id": k.get("chunk_id")}
            for i, m in enumerate(record.turn_metadata)
            for k in m.get("knowledge") or []
        ],
        "error": record.error,
    }


def sample(scenarios: list[Scenario], n: int | None) -> list[Scenario]:
    """At most n scenarios, taken in turn from each customer, so a small run covers them all."""
    if not n or n >= len(scenarios):
        return scenarios
    by_customer: dict[str, list[Scenario]] = {}
    for s in scenarios:
        by_customer.setdefault(s.deployment.customer.id, []).append(s)
    queues, picked = list(by_customer.values()), list[Scenario]()
    while len(picked) < n:
        for q in queues:
            if q and len(picked) < n:
                picked.append(q.pop(0))
    return picked


def _held(limiter: RateLimiter) -> bool:
    return limiter.stats.waiting > 0


class Throttles:
    """One limiter and LLM HTTP client per primary model, for the whole run (D53)."""

    def __init__(self, limits: Limits | None, throttle: bool, max_retries: int) -> None:
        self.override, self.throttle, self.max_retries = limits, throttle, max_retries
        self._by_model: dict[str, tuple[RateLimiter, httpx2.AsyncClient]] = {}

    def for_scenario(self, s: Scenario) -> tuple[RateLimiter, httpx2.AsyncClient]:
        p = s.deployment.providers.llm
        key = f"{p.provider}/{p.model}"
        if key not in self._by_model:
            found = self.override or limits_for(p.provider, p.model, cost.groq_plan())
            limiter = RateLimiter(found if self.throttle and found else UNLIMITED)
            transport = ThrottledTransport(limiter, max_retries=self.max_retries)
            self._by_model[key] = (limiter, httpx2.AsyncClient(transport=transport))
        return self._by_model[key]

    async def aclose(self) -> None:
        for _, client in self._by_model.values():
            await client.aclose()


def saver(dsn: str, s: Scenario) -> Callable[[Transcript], Awaitable[None]]:
    """Store a live call as the server does (calls and transcript_turns, the rule-pass
    redaction, D18), so the post-call workflow can run on it (`make postcall-start CALL=`)."""

    async def save(t: Transcript) -> None:
        await asyncio.to_thread(save_transcript, dsn, t, redactor_for(s.deployment))
        print(f"saved call {t.call_id} ({s.name})", file=sys.stderr)

    return save


def _tokens(usage: dict[str, Any]) -> int:
    return int(usage.get("llm_input_tokens", 0)) + int(usage.get("llm_output_tokens", 0))


def over_budget(spent: int, s: Scenario, max_tokens: int | None) -> bool:
    """Would one more call of `s` take the run past `max_tokens` LLM tokens? Judged on the
    estimate (cost.estimate, which errs high), before the call is made."""
    if max_tokens is None:
        return False
    est = cost.estimate(s)
    return spent + est.llm_input_tokens + est.llm_output_tokens > max_tokens


async def _live(
    scenarios: list[Scenario], runs: int, conditions: list[audio.Condition],
    throttles: Throttles | None = None, dsn: str | None = None,
    max_tokens: int | None = None,
) -> list[tuple[str, Scenario, Record]]:  # fmt: skip
    key = os.environ["DEEPGRAM_API_KEY"]
    voices = {c.voice: DeepgramCallerVoice(key, model=c.voice) for c in conditions}
    throttles = throttles or Throttles(None, True, 4)
    out: list[tuple[str, Scenario, Record]] = []
    try:
        for s in scenarios:
            limiter, http = throttles.for_scenario(s)
            for c in conditions:
                for n in range(1, runs + 1):
                    spent = sum(_tokens(r.usage) for _, _, r in out)
                    if over_budget(spent, s, max_tokens):
                        print(f"SKIPPED {s.name}: {spent:,} LLM tokens spent; another call would "
                              f"pass --max-tokens {max_tokens:,}", file=sys.stderr)  # fmt: skip
                        continue
                    await limiter.pace()  # a full minute's budget for each call
                    waited, limited = limiter.stats.waited_s, limiter.stats.rate_limited
                    record = await run_live(
                        s, env=os.environ, voice=voices[c.voice], condition=c,
                        services=live_services(s, http), held=partial(_held, limiter),
                        save=saver(dsn, s) if dsn else None,
                    )  # fmt: skip
                    record.usage["llm_throttled_s"] = round(limiter.stats.waited_s - waited, 2)
                    record.usage["llm_rate_limited"] = limiter.stats.rate_limited - limited
                    name = s.name + (f" [{c.name}]" if conditions != [audio.CONDITIONS["clean"]]
                                     else "") + (f" #{n}" if runs > 1 else "")  # fmt: skip
                    out.append((name, s, record))
    finally:
        for v in voices.values():
            await v.aclose()
        await throttles.aclose()
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--scenario", default="*",
                        help="a glob, or several comma-separated (clinic/slot_taken,clinic/interruption)")  # fmt: skip
    parser.add_argument("--mode", choices=["fake", "live"], default="fake")
    parser.add_argument(
        "--runs", type=int, default=1, help="live: runs (repeats) per scenario; 1 on the free plan"
    )
    parser.add_argument(
        "--sample",
        type=int,
        metavar="N",
        help="live: only N scenarios, taken in turn from each customer",
    )
    parser.add_argument(
        "--llm-rpm",
        type=int,
        help="live: LLM requests a minute to keep to "
        "(default: the Groq free plan's, when that is the plan)",
    )
    parser.add_argument("--llm-tpm", type=int, help="live: LLM tokens a minute to keep to")
    parser.add_argument(
        "--no-throttle",
        action="store_true",
        help="live: don't hold requests (a 429 is still waited out)",
    )
    parser.add_argument("--max-429-retries", type=int, default=4,
                        help="live: retries of a rate-limited LLM request")  # fmt: skip
    parser.add_argument("--dry-run", action="store_true",
                        help="live: print the plan and estimated cost; call nothing")  # fmt: skip
    parser.add_argument("--conditions", default="clean",
                        help=f"live: audio conditions, comma-separated or 'all' "
                             f"({', '.join(audio.CONDITIONS)})")  # fmt: skip
    parser.add_argument(
        "--max-tokens", type=int, metavar="N",
        help="live: stop starting calls once another would take the run past N LLM tokens "
             "(spent so far plus the next call's estimate)",
    )  # fmt: skip
    parser.add_argument("--json", type=Path)
    parser.add_argument(
        "--save-calls", action="store_true",
        help="live: store each call in DATABASE_URL like the server, for the post-call plane",
    )  # fmt: skip
    args = parser.parse_args(argv)
    try:
        conditions = audio.parse(args.conditions)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    if args.mode == "fake" and [c.name for c in conditions] != ["clean"]:
        print("audio conditions apply to live runs (the fake run has no audio)", file=sys.stderr)
        return 2
    logger.remove()  # Pipecat's DEBUG chatter; scorers capture their own copy at INFO
    logger.add(sys.stderr, level="WARNING")
    if args.runs < 1 or (args.sample is not None and args.sample < 1):
        print("--runs and --sample must be at least 1", file=sys.stderr)
        return 2
    if (args.llm_rpm is None) != (args.llm_tpm is None):
        print("--llm-rpm and --llm-tpm go together", file=sys.stderr)
        return 2
    scenarios = list({s.name: s for p in args.scenario.split(",") if p.strip()
                      for s in discover(p.strip())}.values())  # fmt: skip
    if not scenarios:
        print(f"no scenario matches {args.scenario!r}", file=sys.stderr)
        return 2
    if args.mode == "live":
        scenarios = sample(scenarios, args.sample)
        print(cost.plan(scenarios, args.runs, conditions))
        if args.dry_run:
            return 0
        missing = missing_keys(os.environ, scenarios)
        if missing:
            print(f"live run needs {', '.join(missing)} (e.g. uv run --env-file .env ...); "
                  "use --dry-run to see the plan without them", file=sys.stderr)  # fmt: skip
            return 2
        limits = Limits(args.llm_rpm, args.llm_tpm) if args.llm_rpm and args.llm_tpm else None
        throttles = Throttles(limits, not args.no_throttle, args.max_429_retries)
        dsn = os.environ.get("DATABASE_URL") if args.save_calls else None
        if args.save_calls and not dsn:
            print("--save-calls needs DATABASE_URL", file=sys.stderr)
            return 2
        traced = setup_tracing(os.environ)  # one trace per call, as in production (D27)
        runs = asyncio.run(_live(scenarios, args.runs, conditions, throttles, dsn, args.max_tokens))
        if traced:
            flush_tracing()
    else:
        runs = [(s.name, s, asyncio.run(run_scenario(s))) for s in scenarios]
    results = [(name, score(s, record)) for name, s, record in runs]
    print(table(results))
    if args.mode == "live":
        spent = [cost.actual(s, r.usage).total_usd for _, s, r in runs]
        print(
            f"\nActual cost from usage metrics: ${sum(spent):.4f} "
            f"(list prices as of {cost.PRICES_AS_OF}; Groq on the {cost.groq_plan()} plan)"
        )
        held = sum(r.usage.get("llm_throttled_s", 0) for _, _, r in runs)
        limited = sum(r.usage.get("llm_rate_limited", 0) for _, _, r in runs)
        if held or limited:
            print(f"LLM rate limits: {held:.0f} s held mid-call, {limited:.0f} 429s waited out; "
                  "latency is reported but not gated for the runs it touched.")  # fmt: skip
    failed = [
        (n, sc.name, sc.detail) for n, scores in results for sc in scores if sc.passed is False
    ]
    for name, scorer, detail in failed:
        print(f"FAIL {name} {scorer}: {detail}", file=sys.stderr)
    for name, _, record in runs:
        if record.error:
            print(f"ERROR {name}: {record.error}", file=sys.stderr)
    if args.json:
        rows: list[dict[str, Any]] = []
        for (name, s, record), (_, scores) in zip(runs, results, strict=True):
            row: dict[str, Any] = {"scenario": name, "condition": record.condition,
                                   "scores": [sc.__dict__ for sc in scores]}  # fmt: skip
            row.update(_trace(record))
            # The runtime's own INFO lines for the call, as production logs them (no PII: the
            # no_pii_in_logs scorer checks these same lines), so a live failure can be traced
            # to the decision that made it: a read-back reply left to the LLM, and why (D77).
            row["logs"] = [json.loads(line) for line in record.logs]
            if args.mode == "live":
                row["call_id"] = record.call_id
                row["usage"] = record.usage
                row["usd"] = cost.actual(s, record.usage).usd
                row["transcript"] = record.transcript  # already redacted (D18)
            rows.append(row)
        args.json.write_text(json.dumps(rows, indent=2))
    print(f"{len(results)} runs, {len(failed)} failures", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
