"""Print the output guardrail's events from an evals `--json` file (D59, D68, D70).

    uv run python -m evals.events live-tonight.json --kinds reasoning_leak,repeated_question

One line per event: scenario, agent turn, kind, reason and what it was (categories and
counts, never the words), then a count per kind. With `--kinds`, only those kinds; kinds asked
for and never seen are listed as none, so a quiet run reads as a result, not as nothing.
"""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any


def events(rows: list[dict[str, Any]], kinds: list[str] | None = None) -> list[dict[str, Any]]:
    found = []
    for row in rows:
        for g in row.get("guardrail") or []:
            if kinds is None or g.get("kind") in kinds:
                found.append({"scenario": row.get("scenario"), **g})
    return found


def report(rows: list[dict[str, Any]], kinds: list[str] | None = None) -> str:
    found = events(rows, kinds)
    lines = [f"Guardrail events{' (' + ', '.join(kinds) + ')' if kinds else ''}:"]
    for e in found:
        source = json.dumps(e.get("source") or {}, sort_keys=True)
        lines.append(f"  {e['scenario']} turn {e.get('turn')}: {e.get('kind')} "
                     f"({e.get('reason')}) {source}")  # fmt: skip
    counts = Counter(str(e.get("kind")) for e in found)
    for kind in kinds or []:
        counts.setdefault(kind, 0)
    if not counts:
        lines.append("  none")
    for kind, n in sorted(counts.items()):
        lines.append(f"  {kind}: {n}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("json", type=Path, help="the file `evals.run --json` wrote")
    parser.add_argument("--kinds", help="comma-separated kinds to show (default: all)")
    args = parser.parse_args(argv)
    if not args.json.exists():
        print(f"{args.json}: not written (the run stopped before the end?)", file=sys.stderr)
        return 2
    kinds = [k.strip() for k in args.kinds.split(",") if k.strip()] if args.kinds else None
    print(report(json.loads(args.json.read_text()), kinds))
    return 0


if __name__ == "__main__":
    sys.exit(main())
