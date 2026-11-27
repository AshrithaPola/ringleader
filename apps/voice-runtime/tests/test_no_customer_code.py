"""The runtime holds no customer's conversation graph (D31): every graph lives in its
deployment.yaml. These fail if customer-specific graph code comes back into the runtime."""

import ast
import inspect
from pathlib import Path

import pytest

from voice_runtime import flows
from voice_runtime.config import load_deployment
from voice_runtime.gateway import catalog

ROOT = Path(__file__).resolve().parents[3]
RUNTIME = ROOT / "apps/voice-runtime/src/voice_runtime"
GENERATED = {RUNTIME / "gateway_models.py", RUNTIME / "config/models.py"}
DEPLOYMENTS = [load_deployment(p) for p in sorted(ROOT.glob("deployments/*/deployment.yaml"))]
# Tools every deployment shares, which the platform itself drives (escalation, D24).
PLATFORM_TOOLS = {"escalate_to_human"}
# Nodes the platform adds to every graph (BaseFlow), whatever the deployment says.
PLATFORM_NODES = {"end", "transfer", "after_hours", "no_transfer"}


def _strings(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    return {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and id(node) not in docstrings
    }  # fmt: skip


def _runtime_files() -> list[Path]:
    return [p for p in sorted(RUNTIME.rglob("*.py")) if p not in GENERATED]


def test_there_are_deployments_to_check() -> None:
    assert len(DEPLOYMENTS) >= 2


@pytest.mark.parametrize("path", _runtime_files(), ids=lambda p: str(p.relative_to(RUNTIME)))
def test_no_runtime_code_names_a_customer_tool(path: Path) -> None:
    """A graph built in code has to name the tools it calls; config-driven code never does."""
    named = _strings(path) & (set(catalog()) - PLATFORM_TOOLS)
    assert not named, f"{path.name} names customer tools {sorted(named)}: put them in a flow:"


def test_the_flow_module_names_no_deployment_node() -> None:
    nodes = {n for d in DEPLOYMENTS for n in d.flow.nodes} - PLATFORM_NODES
    named = _strings(RUNTIME / "flows.py") & nodes
    assert not named, f"flows.py names deployment nodes {sorted(named)}: put them in a flow:"


def test_no_runtime_code_names_a_customer() -> None:
    ids = {d.customer.id for d in DEPLOYMENTS} | {d.customer.name for d in DEPLOYMENTS}
    for path in _runtime_files():
        if path.name == "server.py":
            continue  # its default deployment path is a CLI default, not graph code
        assert not _strings(path) & ids, path.name


def test_the_only_graph_is_the_config_graph() -> None:
    graphs = [
        cls for _, cls in inspect.getmembers(flows, inspect.isclass)
        if issubclass(cls, flows.BaseFlow) and cls is not flows.BaseFlow
    ]  # fmt: skip
    assert graphs == [flows.ConfigFlow]


def test_every_deployment_brings_its_own_graph() -> None:
    for d in DEPLOYMENTS:
        assert d.flow.nodes, d.customer.id
