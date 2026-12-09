"""The second customer: an IT helpdesk whose graph lives in its deployment.yaml (D26).

Nothing in the runtime knows this customer; these tests check its YAML graph does what the
clinic's graph does (both are YAML now, D31): tools per node, the verification gate, escalation from anywhere,
and that neither customer can reach the other's tools.
"""

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml
from test_flows import CLINIC, Action, Call, FakeGateway

from voice_runtime.compliance import opening
from voice_runtime.config import DeploymentConfigError, load_deployment
from voice_runtime.flows import ConfigFlow, FlowGateError, flow_for
from voice_runtime.gateway import GatewayClient, GatewaySettings, catalog
from voice_runtime.redaction import redactor_for

ROOT = Path(__file__).parents[3]
HELPDESK_PATH = ROOT / "deployments/it-helpdesk-demo/deployment.yaml"
HELPDESK = load_deployment(HELPDESK_PATH)
CT = ZoneInfo("America/Chicago")
OPEN = datetime(2030, 3, 4, 10, 0, tzinfo=CT)  # Monday 10 AM
CLOSED = datetime(2030, 3, 4, 21, 0, tzinfo=CT)
EMPLOYEE = {"employee_id": "E10234", "phone_last4": "0111"}
CLINIC_TOOLS = {t for t, e in catalog().items() if e.get("subject") == "patient"} | {
    "search_open_slots"
}
HELPDESK_TOOLS = {t for t, e in catalog().items() if e.get("subject") == "employee"}
G = {"escalate_to_human", "search_knowledge"}

NEW_TICKET: dict[str, list[Action]] = {
    "greet": [("call", "start_verification", {})],
    "verify": [("call", "verify_employee", EMPLOYEE)],
    "triage": [("call", "report_problem", {})],
    "new_ticket": [
        ("say", "Your VPN drops every hour since Monday, right?"),
        ("call", "create_ticket", {"category": "vpn", "summary": "VPN drops hourly since Monday"}),
    ],
    "wrap_up": [("call", "end_call", {})],
}


def helpdesk_call(
    script: dict[str, list[Action]], gw: FakeGateway | None = None, **kw: Any
) -> Call:
    return Call(script, gw, d=HELPDESK, now=kw.pop("now", OPEN), **kw)


def test_both_customers_use_the_graph_in_their_own_config() -> None:
    client = GatewayClient(GatewaySettings("http://x", "t" * 32), "c")
    assert isinstance(flow_for(HELPDESK, client), ConfigFlow)
    assert isinstance(flow_for(CLINIC, client), ConfigFlow)


def test_new_ticket_walks_the_yaml_graph() -> None:
    call = helpdesk_call(NEW_TICKET).run("My VPN keeps dropping.", "Yes.")
    assert call.nodes() == ["greet", "verify", "triage", "new_ticket", "wrap_up"]
    assert call.gateway.tools_called() == ["verify_employee", "create_ticket"]
    _tool, body = call.gateway.calls[-1]
    assert body["category"] == "vpn" and body["idempotency_key"].startswith(
        call.flow.client.call_id
    )
    assert call.tts.said[0] == opening(HELPDESK)
    assert "Thanks for calling. Goodbye!" in call.tts.said


def test_each_yaml_node_exposes_only_its_tools() -> None:
    call = helpdesk_call(NEW_TICKET).run("VPN.", "Yes.")
    assert call.tools_at("greet") == G | {"start_verification"}
    assert call.tools_at("verify") == G | {"verify_employee"}
    assert call.tools_at("triage") == G | {"report_problem", "check_ticket", "reset_password"}
    assert call.tools_at("new_ticket") == G | {"create_ticket", "something_else"}
    assert call.tools_at("wrap_up") == G | {"another_request", "end_call"}


def test_the_helpdesk_never_sees_a_clinic_tool_and_the_clinic_never_a_helpdesk_tool() -> None:
    helpdesk = helpdesk_call(NEW_TICKET).run("VPN.", "Yes.")
    assert not set().union(*(t for _, t in helpdesk.llm.seen)) & CLINIC_TOOLS
    from test_flows import HAPPY_BOOKING

    clinic = Call(HAPPY_BOOKING).run("Book.", "Yes.")
    assert not set().union(*(t for _, t in clinic.llm.seen)) & HELPDESK_TOOLS


def test_password_reset_path() -> None:
    script: dict[str, list[Action]] = {
        **NEW_TICKET,
        "triage": [("call", "reset_password", {})],
        "password_reset": [("call", "request_password_reset", {"system": "sso"})],
    }
    call = helpdesk_call(script).run("I'm locked out.", "SSO.")
    assert call.nodes() == ["greet", "verify", "triage", "password_reset", "wrap_up"]
    assert call.gateway.calls[-1][1]["system"] == "sso"


def test_ticket_status_stays_until_the_caller_is_done() -> None:
    script: dict[str, list[Action]] = {
        **NEW_TICKET,
        "triage": [("call", "check_ticket", {})],
        "ticket_status": [
            ("call", "get_ticket_status", {"ticket_number": "INC-004211"}),
            ("say", "It's open."),
            ("call", "done", {}),
        ],
    }
    call = helpdesk_call(script).run("Status of my ticket?", "Thanks.", "That's all.")
    assert call.nodes() == ["greet", "verify", "triage", "ticket_status", "wrap_up"]


# -- the verification gate, in YAML too -----------------------------------------------------------


def test_ticket_tools_are_unreachable_before_verification() -> None:
    script: dict[str, list[Action]] = {
        "greet": [("call", "create_ticket", {"category": "vpn", "summary": "VPN broken again"}),
                  ("call", "report_problem", {}), ("call", "start_verification", {})],
        "verify": [("call", "request_password_reset", {"system": "sso"})],
    }  # fmt: skip
    gw = FakeGateway(verify_employee=[(200, {"verified": False, "attempts_remaining": 2})])
    call = helpdesk_call(script, gw).run("Ticket!", "Again.", "Again.", "Reset.")
    for node, tools in call.llm.seen:
        if node in ("greet", "verify"):
            assert not tools & HELPDESK_TOOLS - {"verify_employee"}, node
    assert set(call.llm.refused) == {"create_ticket", "report_problem", "request_password_reset"}
    assert set(call.gateway.tools_called()) <= {"verify_employee"}
    assert "triage" not in call.nodes()


def test_yaml_nodes_that_need_verification_cannot_be_built_unverified() -> None:
    flow = ConfigFlow(HELPDESK, GatewayClient(GatewaySettings("http://x", "t" * 32), "c"))
    unverified = SimpleNamespace(state={"verified": False}, get_current_context=lambda: [])
    for node in ("triage", "new_ticket", "ticket_status", "password_reset", "wrap_up"):
        with pytest.raises(FlowGateError):
            flow.node(node, unverified)  # type: ignore[arg-type]
    flow.node("greet", unverified)  # type: ignore[arg-type]
    flow.node("verify", None)


def test_locked_verification_transfers_with_a_briefing() -> None:
    gw = FakeGateway(verify_employee=[(200, {"verified": False, "attempts_remaining": 0})])
    call = helpdesk_call(NEW_TICKET, gw).run("Help.")
    assert call.gateway.tools_called() == ["verify_employee", "escalate_to_human"]
    [briefing] = call.briefings
    assert briefing.startswith("Hi, this is Max, the virtual assistant.")
    assert "could not be verified" in briefing


def test_a_failed_ticket_stays_put_and_a_retry_works() -> None:
    gw = FakeGateway(create_ticket=[(503, {"error": "internal", "message": "x"})] * 2)
    script = {**NEW_TICKET, "new_ticket": [NEW_TICKET["new_ticket"][1]] * 2}
    call = helpdesk_call(script, gw).run("VPN.", "Try again.")
    assert [t for t in call.gateway.tools_called() if t == "create_ticket"] == ["create_ticket"] * 3
    assert call.nodes()[-1] == "wrap_up"


def test_the_choice_label_reaches_the_briefing() -> None:
    script = {
        **NEW_TICKET,
        "new_ticket": [("call", "escalate_to_human", {"reason": "cannot_help"})],
    }
    call = helpdesk_call(script).run("VPN.")
    assert "They want to report a new problem." in call.briefings[0]


# -- escalation ----------------------------------------------------------------------------------


def test_security_keyword_transfers_from_any_node() -> None:
    script: dict[str, list[Action]] = {"greet": [("say", "Okay, tell me more.")] * 3}
    call = helpdesk_call(script).run("Hi.", "!turn I think we have ransomware on my laptop")
    assert call.gateway.calls[0] == ("escalate_to_human", {"reason": "emergency"})
    assert len(call.briefings) == 1


def test_after_hours_emergency_uses_the_deployments_instruction_not_911() -> None:
    flow = ConfigFlow(HELPDESK, GatewayClient(GatewaySettings("http://x", "t" * 32), "c"))
    text = flow.after_hours(emergency=True)["task_messages"][0]["content"]
    assert "security hotline" in text and "911" not in text
    clinic = ConfigFlow(CLINIC, GatewayClient(GatewaySettings("http://x", "t" * 32), "c"))
    assert "call 911" in clinic.after_hours(emergency=True)["task_messages"][0]["content"]


def test_after_hours_escalation_doesnt_ring_an_empty_desk() -> None:
    script = {"greet": [("call", "escalate_to_human", {"reason": "caller_requested"})]}
    call = helpdesk_call(script, now=CLOSED).run("A technician please.")
    assert call.nodes() == ["greet", "after_hours"]
    assert call.briefings == []


# -- config validation ---------------------------------------------------------------------------


def _variant(tmp_path: Path, mutate: Any) -> Path:
    raw = yaml.safe_load(HELPDESK_PATH.read_text())
    mutate(raw)
    path = tmp_path / "deployment.yaml"
    path.write_text(yaml.safe_dump(raw))
    return path


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda r: r["flow"].update(start="nowhere"), "flow.start: no node named 'nowhere'"),
        (lambda r: r["flow"]["nodes"]["greet"].update(requires_verified=True), "first node can't require"),
        (lambda r: r["flow"]["nodes"]["new_ticket"].update(requires_verified=False), "set requires_verified"),
        (lambda r: r["flow"]["nodes"]["triage"].update(tools=["book_appointment"]), "'book_appointment' is not in tools.enabled"),
        (lambda r: r["flow"]["nodes"]["triage"]["choices"][0].update(to="mars"), "no node named 'mars'"),
        (lambda r: r["flow"]["nodes"]["triage"].update(on_verified="wrap_up"), "has no verification tool"),
        (lambda r: r["flow"]["nodes"]["new_ticket"].update(next={"get_ticket_status": "wrap_up"}), "not one of this node's tools"),
        (lambda r: r["flow"]["nodes"]["triage"]["choices"][0].update(name="escalate_to_human"), "already used here"),
    ],
    ids=["start", "start-verified", "ungated-tool", "clinic-tool", "dangling", "on-verified", "next", "name-clash"],
)  # fmt: skip
def test_bad_graphs_fail_at_load(tmp_path: Path, mutate: Any, expected: str) -> None:
    with pytest.raises(DeploymentConfigError) as e:
        load_deployment(_variant(tmp_path, mutate))
    assert expected in str(e.value)


def _clinic_nodes(r: dict[str, Any]) -> dict[str, Any]:
    nodes: dict[str, Any] = r["flow"]["nodes"]
    return nodes


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda r: _clinic_nodes(r)["offer_slots"]["choices"][0].update(pick={"slot_id": "rooms"}), "no offers list 'rooms'"),
        (lambda r: _clinic_nodes(r)["confirm_booking"].update(fill={"cancel_appointment": {"appointment_id": "appointment_id"}}), "not one of this node's tools"),
        (lambda r: _clinic_nodes(r)["confirm_booking"].update(fill={"book_appointment": {"room": "slot_id"}}), "has no field 'room'"),
        (lambda r: _clinic_nodes(r)["confirm_booking"].update(fill={"book_appointment": {"slot_id": "seat"}}), "no choice picks 'seat'"),
        (lambda r: _clinic_nodes(r)["confirm_booking"]["on_error"]["slot_unavailable"].update(to="mars"), "no node named 'mars'"),
        (lambda r: r["flow"]["offers"]["slots"]["from"][0].update(tool="create_ticket"), "'create_ticket' is not in tools.enabled"),
        (lambda r: r.pop("flow"), "flow"),
    ],
    ids=["pick-list", "fill-tool", "fill-field", "fill-pick", "on-error", "offer-tool", "no-flow"],
)  # fmt: skip
def test_bad_clinic_constraints_fail_at_load(tmp_path: Path, mutate: Any, expected: str) -> None:
    raw = yaml.safe_load((ROOT / "deployments/clinic-demo/deployment.yaml").read_text())
    mutate(raw)
    path = tmp_path / "deployment.yaml"
    path.write_text(yaml.safe_dump(raw))
    with pytest.raises(DeploymentConfigError) as e:
        load_deployment(path)
    assert expected in str(e.value)


# -- redaction for a helpdesk transcript ---------------------------------------------------------


def test_helpdesk_transcripts_redact_employee_ids() -> None:
    r = redactor_for(HELPDESK)
    assert r.redact("My employee ID is E10234.")[0] == "My employee ID is [EMPLOYEE_ID]."
    assert (
        r.redact("It's badge number one zero two three four.")[0]
        == "It's badge number [EMPLOYEE_ID]."
    )
    # Uncued letters-and-digits ids get the first id type the policy lists: employee_id here.
    assert r.redact("Reference E10234 please.")[0] == "Reference [EMPLOYEE_ID] please."
