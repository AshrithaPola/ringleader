"""python -m voice_runtime.config deployments/*/deployment.yaml — exit 1 on any invalid file."""

import sys
from pathlib import Path

from voice_runtime.config import DeploymentConfigError, load_deployment


def main(paths: list[str]) -> int:
    if not paths:
        print("usage: python -m voice_runtime.config <deployment.yaml>...", file=sys.stderr)
        return 2
    failed = False
    for p in paths:
        try:
            d = load_deployment(Path(p))
        except DeploymentConfigError as e:
            print(e, file=sys.stderr)
            failed = True
        else:
            print(f"{p}: ok ({d.customer.id})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
