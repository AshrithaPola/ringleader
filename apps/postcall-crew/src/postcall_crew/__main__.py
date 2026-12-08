"""The crew from the command line.

python -m postcall_crew plan [deployments/*/deployment.yaml] [--calls-per-day N]
    Dry run: estimated tokens and cost per call, per deployment. Calls nothing.
python -m postcall_crew run call.json [--fake]
    One CrewInput (JSON) through the crew; prints the CrewResult. Without --fake this
    calls the deployment's model and needs its key (GROQ_API_KEY by default, D53): free on
    Groq's free plan (rate-limited), billed on its Developer plan or on Claude.
"""

import argparse
import json
import sys
from pathlib import Path

import yaml

from postcall_crew.cost import plan
from postcall_crew.crew import run
from postcall_crew.llms import FakeLLM, production_llm
from postcall_models import CrewInput

REPO = Path(__file__).resolve().parents[4]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="postcall_crew", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan", help="dry run: estimated cost per call; calls nothing")
    p.add_argument("deployments", nargs="*", type=Path)
    p.add_argument("--calls-per-day", type=int, default=0)
    r = sub.add_parser("run", help="one call through the crew")
    r.add_argument("input", type=Path)
    r.add_argument("--fake", action="store_true", help="use the fake LLM (free, keyless)")
    args = parser.parse_args(argv)

    if args.cmd == "plan":
        paths = args.deployments or sorted(REPO.glob("deployments/*/deployment.yaml"))
        print(plan([yaml.safe_load(p.read_text()) for p in paths], args.calls_per_day))
        return 0
    inp = CrewInput.model_validate_json(args.input.read_text())
    llm = FakeLLM() if args.fake else production_llm(inp.llm_model, inp.max_output_tokens)
    print(json.dumps(run(inp, llm).model_dump(mode="json"), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
