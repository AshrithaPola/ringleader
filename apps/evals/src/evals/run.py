"""Run eval scenarios and print a results table (D29).

    uv run python -m evals.run                      # every scenario, fake LLM (the CI gate)
    uv run python -m evals.run --scenario clinic    # a subset (substring of the path)
    uv run python -m evals.run --mode live          # real LLM and providers: pending keys
    uv run python -m evals.run --json results.json  # also write machine-readable results

Exit code 1 if any scorer fails, so CI can gate on it.
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from loguru import logger

from evals.scenario import discover
from evals.scorers import Score, score
from evals.sim import run_scenario

LIVE_KEYS = ("DEEPGRAM_API_KEY", "ANTHROPIC_API_KEY")


def table(results: list[tuple[str, list[Score]]]) -> str:
    names = [s.name for s in results[0][1]] if results else []
    mark = {True: "pass", False: "FAIL", None: "-"}
    lines = ["| scenario | " + " | ".join(names) + " |", "|---" * (len(names) + 1) + "|"]
    for scenario, scores in results:
        cells = [mark[s.passed] if s.name != "latency" else s.detail.split(" (")[0] for s in scores]
        lines.append(f"| {scenario} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scenario", default="*")
    parser.add_argument("--mode", choices=["fake", "live"], default="fake")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args(argv)
    logger.remove()  # Pipecat's DEBUG chatter; scorers capture their own copy at INFO
    logger.add(sys.stderr, level="WARNING")
    scenarios = discover(args.scenario)
    if args.mode == "live":
        missing = [k for k in LIVE_KEYS if not os.environ.get(k)]
        print(f"live run pending: needs {', '.join(missing) or 'a live runner'} (D29); "
              f"{len(scenarios)} scenarios ready")  # fmt: skip
        return 0
    results = []
    for s in scenarios:
        record = asyncio.run(run_scenario(s, args.mode))
        results.append((s.name, score(s, record)))
    print(table(results))
    failed = [
        (n, sc.name, sc.detail) for n, scores in results for sc in scores if sc.passed is False
    ]
    for name, scorer, detail in failed:
        print(f"FAIL {name} {scorer}: {detail}", file=sys.stderr)
    if args.json:
        args.json.write_text(json.dumps(
            [{"scenario": n, "scores": [s.__dict__ for s in scores]} for n, scores in results], indent=2
        ))  # fmt: skip
    print(f"{len(results)} scenarios, {len(failed)} failures", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
