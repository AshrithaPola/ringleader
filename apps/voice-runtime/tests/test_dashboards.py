"""Grafana dashboards only query metrics the runtime exports (a renamed metric breaks a panel)."""

import json
import re
from pathlib import Path

import pytest
from prometheus_client import REGISTRY

import voice_runtime.observability  # noqa: F401  registers the metrics

DASHBOARDS = sorted(
    (Path(__file__).parents[3] / "infra/grafana/provisioning/dashboards").glob("*.json")
)
# Queries Temporal's worker metrics, not the runtime's: checked against a real worker's scrape
# in apps/postcall/tests/test_workflow.py.
RUNTIME_DASHBOARDS = [p for p in DASHBOARDS if p.name != "postcall.json"]
SUFFIXES = ("_bucket", "_count", "_sum", "_total", "_created")


def exported() -> set[str]:
    names = set()
    for metric in REGISTRY.collect():
        names.add(metric.name)
        names.update(sample.name for sample in metric.samples)
    return names


@pytest.mark.parametrize("path", RUNTIME_DASHBOARDS, ids=lambda p: p.name)
def test_dashboard_metrics_exist(path: Path) -> None:
    dashboard = json.loads(path.read_text())
    used = set(re.findall(r"\bringleader_[a-z_]+", json.dumps(dashboard)))
    assert used, "no ringleader metrics queried"
    known = exported()
    missing = {
        m for m in used if m not in known and not any(m.removesuffix(s) in known for s in SUFFIXES)
    }
    assert not missing, f"{path.name} queries unknown metrics: {sorted(missing)}"


def test_dashboards_have_unique_uids() -> None:
    uids = [json.loads(p.read_text())["uid"] for p in DASHBOARDS]
    assert len(uids) == len(set(uids))
