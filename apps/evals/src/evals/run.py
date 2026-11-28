"""Run eval scenarios and print a results table (D29, D33).

    uv run python -m evals.run                                # every scenario, fake LLM (the CI gate)
    uv run python -m evals.run --scenario clinic              # a subset (substring of the path)
    uv run python -m evals.run --mode live --dry-run          # the live plan and its estimated cost
    uv run python -m evals.run --mode live --dry-run --conditions all   # x every audio condition
    uv run python -m evals.run --scenario redteam             # the red-team set (D43)
    uv run --env-file .env python -m evals.run --mode live --runs 3   # real models (needs keys)
    uv run python -m evals.run --json results.json            # also write machine-readable results

Exit code 1 if any scorer fails, so CI can gate on it; 2 if a live run is missing keys.
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from loguru import logger

from evals import audio, cost
from evals.live import DeepgramCallerVoice, missing_keys, run_live
from evals.scenario import Scenario, discover
from evals.scorers import Score, score
from evals.sim import Record, run_scenario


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


async def _live(
    scenarios: list[Scenario], runs: int, conditions: list[audio.Condition]
) -> list[tuple[str, Scenario, Record]]:
    key = os.environ["DEEPGRAM_API_KEY"]
    voices = {c.voice: DeepgramCallerVoice(key, model=c.voice) for c in conditions}
    out = []
    try:
        for s in scenarios:
            for c in conditions:
                for n in range(1, runs + 1):
                    record = await run_live(s, env=os.environ, voice=voices[c.voice], condition=c)
                    name = s.name + (f" [{c.name}]" if conditions != [audio.CONDITIONS["clean"]]
                                     else "") + (f" #{n}" if runs > 1 else "")  # fmt: skip
                    out.append((name, s, record))
    finally:
        for v in voices.values():
            await v.aclose()
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--scenario", default="*")
    parser.add_argument("--mode", choices=["fake", "live"], default="fake")
    parser.add_argument("--runs", type=int, default=1, help="live: runs per scenario")
    parser.add_argument("--dry-run", action="store_true",
                        help="live: print the plan and estimated cost; call nothing")  # fmt: skip
    parser.add_argument("--conditions", default="clean",
                        help=f"live: audio conditions, comma-separated or 'all' "
                             f"({', '.join(audio.CONDITIONS)})")  # fmt: skip
    parser.add_argument("--json", type=Path)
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
    scenarios = discover(args.scenario)
    if args.mode == "live":
        print(cost.plan(scenarios, args.runs, conditions))
        if args.dry_run:
            return 0
        missing = missing_keys(os.environ)
        if missing:
            print(f"live run needs {', '.join(missing)} (e.g. uv run --env-file .env ...); "
                  "use --dry-run to see the plan without them", file=sys.stderr)  # fmt: skip
            return 2
        runs = asyncio.run(_live(scenarios, args.runs, conditions))
    else:
        runs = [(s.name, s, asyncio.run(run_scenario(s))) for s in scenarios]
    results = [(name, score(s, record)) for name, s, record in runs]
    print(table(results))
    if args.mode == "live":
        spent = [cost.actual(s, r.usage).total_usd for _, s, r in runs]
        print(f"\nActual cost from usage metrics: ${sum(spent):.4f} "
              f"(list prices as of {cost.PRICES_AS_OF})")  # fmt: skip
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
            if args.mode == "live":
                row["usage"] = record.usage
                row["usd"] = cost.actual(s, record.usage).usd
                row["transcript"] = record.transcript  # already redacted (D18)
            rows.append(row)
        args.json.write_text(json.dumps(rows, indent=2))
    print(f"{len(results)} runs, {len(failed)} failures", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
