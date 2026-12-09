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


def test_a_trace_links_to_the_logs_of_every_service_in_it() -> None:
    """Tempo -> Loki (D65): the query names each service that pushes logs, as each names
    itself, and Loki's lines link back to Tempo by their trace_id."""
    import yaml

    root = Path(__file__).parents[3]
    sources = {
        "voice-runtime": "apps/voice-runtime/src/voice_runtime/observability.py",
        "tool-gateway": "apps/tool-gateway/src/logging.ts",
        "postcall-worker": "apps/postcall/src/postcall/worker.py",
        "postcall-crew": "apps/postcall-crew/src/postcall_crew/worker.py",
    }
    for service, path in sources.items():
        assert f'"{service}"' in (root / path).read_text(), f"{path} no longer logs as {service}"
    config = yaml.safe_load(
        (root / "infra/grafana/provisioning/datasources/tempo-loki.yml").read_text()
    )
    by_uid = {d["uid"]: d for d in config["datasources"]}
    link = by_uid["tempo"]["jsonData"]["tracesToLogsV2"]
    assert link["datasourceUid"] == "loki"
    named = re.search(r'service=~"([^"]+)"', link["query"])
    assert named and set(named.group(1).split("|")) == set(sources)
    assert "${__trace.traceId}" in link["query"]
    [derived] = by_uid["loki"]["jsonData"]["derivedFields"]
    assert derived["datasourceUid"] == "tempo"
    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    for line in (json.dumps({"trace_id": trace_id}), f'{{"trace_id":"{trace_id}"}}'):
        m = re.search(derived["matcherRegex"], line)  # Python's and the gateway's JSON
        assert m and m.group(1) == trace_id


def test_the_guardrail_rewrite_rate_is_rewrites_over_checks() -> None:
    """D70: a panel for the rewrite rate over time, per deployment, next to the counts by kind."""
    path = next(p for p in DASHBOARDS if p.name == "voice-runtime.json")
    panels = {p["title"]: p for p in json.loads(path.read_text())["panels"]}
    rate = panels["Guardrail rewrite rate"]
    (target,) = rate["targets"]
    rewrites, checks = target["expr"].split(" / ")
    assert 'verdict="rewrite"' in rewrites and "by (deployment)" in rewrites
    assert "ringleader_guardrail_checks_total" in checks and "by (deployment)" in checks
    assert rate["fieldConfig"]["defaults"]["unit"] == "percentunit"
    counts = panels["Guardrail rewrites"]
    assert counts["gridPos"]["y"] == rate["gridPos"]["y"]  # side by side
    for kind in ("reasoning_leak", "repeated_question", "time", "action", "instructions"):
        assert kind in counts["description"]
