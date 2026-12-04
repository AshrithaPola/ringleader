"""Deployment smoke test: one fake phone call against a running platform, no provider keys.

    python -m evals.smoke --runtime http://ringleader-runtime-clinic-demo:8000

Runs in the kind CI job (`make kind-smoke`) as the Helm chart's test pod, against the voice
runtime's smoke image: the real server with the load test's fake providers (D44), talking to
the real tool gateway and Postgres. One caller (a seeded clinic patient, picked from the
database) asks for their appointments, verifies and hangs up, as in the load test. It passes
when the call completes and the runtime's metrics show verify_caller and
find_patient_appointments answered ok by the gateway; with --no-gateway, the call alone.
With --dashboard, it also checks the dashboard's two proxies answer with the admin token it
adds server-side (the gateway's admin API, the warehouse API).
"""

import argparse
import asyncio
import os
import re
import sys

import httpx

from evals import load

TOOLS = ("verify_caller", "find_patient_appointments")


def tool_counts(metrics: str, deployment: str) -> dict[str, float]:
    """ok tool calls per tool, from the runtime's Prometheus text."""
    counts: dict[str, float] = {}
    pattern = re.compile(r"^ringleader_tool_calls_total\{([^}]*)\}\s+(\S+)$", re.MULTILINE)
    for labels, value in pattern.findall(metrics):
        found = dict(re.findall(r'(\w+)="([^"]*)"', labels))
        if found.get("deployment") == deployment and found.get("outcome") == "ok":
            counts[found["tool"]] = counts.get(found["tool"], 0.0) + float(value)
    return counts


def run(runtime: str, patient: tuple[str, str], phone: str, gateway: bool) -> list[str]:
    """The problems found; empty means the smoke test passed."""
    before = tool_counts(httpx.get(f"{runtime}/metrics", timeout=10).text, "clinic-demo")
    lines = load.caller_lines(patient)
    result = asyncio.run(load.one_call(runtime, lines, phone))
    problems = []
    if result.error or result.lines != len(lines):
        problems.append(f"the call failed after {result.lines}/{len(lines)} lines: {result.error}")
    if gateway:
        after = tool_counts(httpx.get(f"{runtime}/metrics", timeout=10).text, "clinic-demo")
        for tool in TOOLS:
            if after.get(tool, 0.0) <= before.get(tool, 0.0):
                problems.append(f"no successful {tool} call reached the gateway")
    return problems


def check_dashboard(base: str, client: httpx.Client, customer: str = "clinic-demo") -> list[str]:
    """The dashboard's proxies reach the gateway's admin API and the warehouse API."""
    problems = []
    deployments = client.get(f"{base}/api/admin/deployments")
    if deployments.status_code != 200 or customer not in deployments.text:
        problems.append(f"dashboard -> gateway admin API: {deployments.status_code}")
    qa = client.get(f"{base}/api/warehouse/qa")
    if qa.status_code != 200:
        problems.append(f"dashboard -> warehouse API: {qa.status_code}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--runtime", required=True, help="the voice runtime's base URL")
    parser.add_argument("--no-gateway", action="store_true", help="check the call alone")
    parser.add_argument("--dashboard", help="the dashboard's base URL, to check its proxies")
    args = parser.parse_args(argv)
    if args.no_gateway:
        name, dob, phone = "Pat Example", "1980-01-02", "+12025550199"
    else:
        name, dob, phone = load.seeded_patient(os.environ["DATABASE_URL"])
    problems = run(args.runtime.rstrip("/"), (name, dob), phone, gateway=not args.no_gateway)
    if args.dashboard:
        with httpx.Client(timeout=10) as client:
            problems += check_dashboard(args.dashboard.rstrip("/"), client)
    for p in problems:
        print(f"smoke: FAIL: {p}", file=sys.stderr)
    if not problems:
        print("smoke: ok: one call completed" + ("" if args.no_gateway else
              " with verify_caller and find_patient_appointments answered by the gateway"))  # fmt: skip
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
