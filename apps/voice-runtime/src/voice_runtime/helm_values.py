"""Helm values for one customer, from its deployment.yaml (D51).

    uv run python -m voice_runtime.helm_values deployments/clinic-demo/deployment.yaml
    make helm-values            # every deployment, into deploy/helm/values/<id>.yaml
    make helm-values CHECK=1    # fail if a committed values file is out of date (CI)

The file is validated first (the same loader the runtime uses), then embedded whole, so the
chart mounts exactly what was validated. Alongside it: the secret keys this customer's voice
runtime needs (the same list the runtime checks at startup, minus the settings that aren't
secrets), the crew's, and the warehouse sink. Secret values never appear here; the chart reads
them from Kubernetes Secrets you create (docs/DEPLOYMENT.md).
"""

import argparse
import sys
from pathlib import Path

import yaml

from voice_runtime.config import Deployment, load_deployment
from voice_runtime.server import required_settings

REPO = Path(__file__).resolve().parents[4]
OUT_DIR = REPO / "deploy/helm/values"
# Required at startup but not secret: set in values (publicBaseUrl, twilioPhoneNumber) or by
# the chart itself (the gateway's in-cluster address).
NOT_SECRET = {"PUBLIC_BASE_URL", "TWILIO_PHONE_NUMBER", "TOOL_GATEWAY_URL"}
CREW_KEYS = {"groq": "GROQ_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}


class _Literal(str):
    """Dumped as a YAML block scalar, so the embedded file stays readable."""


def _literal(dumper: yaml.SafeDumper, value: _Literal) -> yaml.ScalarNode:
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|")


yaml.SafeDumper.add_representer(_Literal, _literal)


def values_for(deployment: Deployment, text: str) -> dict[str, object]:
    keys = [k for k in required_settings(deployment, browser=False) if k not in NOT_SECRET]
    return {
        "customers": {
            deployment.customer.id: {
                "secretKeys": keys,
                "toolsEnabled": bool(deployment.tools.enabled),
                "warehouseSink": deployment.post_call.warehouse.sink,
                "crewSecretKeys": [CREW_KEYS[deployment.post_call.llm.provider]],
                "deploymentYaml": _Literal(text if text.endswith("\n") else text + "\n"),
            }
        }
    }


def _shown(path: Path) -> str:
    return str(path.relative_to(REPO) if path.is_relative_to(REPO) else path)


def render(path: Path) -> tuple[str, str]:
    """(customer id, the values file's text)."""
    deployment = load_deployment(path)
    rel = _shown(path.resolve())
    header = (
        f"# Generated from {rel} by `make helm-values`.\n"
        "# Edit that file and rerun; don't edit this one. Secret values are never here:\n"
        "# docs/DEPLOYMENT.md lists the Kubernetes Secrets to create.\n"
    )
    body = yaml.safe_dump(
        values_for(deployment, path.read_text()), sort_keys=False, width=100, allow_unicode=True
    )
    return deployment.customer.id, header + body


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("paths", nargs="*", type=Path, help="default: every deployment")
    parser.add_argument("--write", action="store_true", help=f"write into {OUT_DIR}")
    parser.add_argument("--check", action="store_true", help="fail if a written file differs")
    args = parser.parse_args(argv)
    paths = args.paths or sorted(REPO.glob("deployments/*/deployment.yaml"))
    stale = []
    for path in paths:
        customer, text = render(path)
        out = OUT_DIR / f"{customer}.yaml"
        if args.check:
            if not out.exists() or out.read_text() != text:
                stale.append(_shown(out))
        elif args.write:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(text)
            print(f"wrote {_shown(out)}", file=sys.stderr)
        else:
            sys.stdout.write(text)
    if stale:
        print(f"out of date (run make helm-values): {', '.join(stale)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
