"""`.env.example` must load whole with `uv run --env-file` (how every make target reads .env).

uv's parser stops at the first line it can't read and drops everything after it, with only a
warning. An unquoted value with a space (`OPERATOR_TOKENS=Local operator=...`) did exactly
that: Temporal's address and payload key, RINGLEADER_ENV and the rest went missing from every
`uv run`, so a fresh clone's `make worker` refused to start."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ENV_EXAMPLE = Path(__file__).resolve().parents[3] / ".env.example"


def _keys() -> list[str]:
    return re.findall(r"^([A-Z][A-Z0-9_]*)=", ENV_EXAMPLE.read_text(), re.MULTILINE)


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")
def test_uv_loads_every_setting_in_env_example() -> None:
    script = "import json, os, sys; print(json.dumps(sorted(k for k in sys.argv[1:] if k in os.environ)))"
    clean = {k: v for k, v in os.environ.items() if k not in _keys()}
    result = subprocess.run(
        ["uv", "run", "--no-sync", "--no-project", "--env-file", str(ENV_EXAMPLE),
         sys.executable, "-c", script, *_keys()],
        capture_output=True, text=True, env=clean, check=True,
    )  # fmt: skip
    assert "Failed to parse" not in result.stderr, result.stderr
    loaded = set(json.loads(result.stdout))
    assert loaded == set(_keys())


def test_values_with_spaces_are_quoted() -> None:
    # Values with spaces must be quoted for both uv and docker compose.
    for line in ENV_EXAMPLE.read_text().splitlines():
        if re.match(r"^[A-Z][A-Z0-9_]*=", line):
            value = line.split("=", 1)[1]
            if " " in value:
                assert value[0] in "\"'" and value[-1] == value[0], line.split("=", 1)[0]
