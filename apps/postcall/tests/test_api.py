"""The dashboard's warehouse API (D38): token, read-only, checklist text from config."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_warehouse import FLAGS, call_load, flagged

from postcall.api import create_app
from postcall.warehouse.local import LocalWarehouse

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def wh(tmp_path: Path) -> LocalWarehouse:
    w = LocalWarehouse(tmp_path / "w.duckdb")
    w.load(call_load("c1", "clinic-demo", {"verified_before_changes": "pass", "read_back": "fail",
                                            "emergency_handled": "n/a"}))  # fmt: skip
    w.load(call_load("c2", "clinic-demo", {"verified_before_changes": "pass", "read_back": "pass",
                                            "emergency_handled": "n/a"}))  # fmt: skip
    return w


def test_every_route_but_health_needs_the_token(wh: LocalWarehouse) -> None:
    client = TestClient(create_app(wh, TOKEN))
    assert client.get("/healthz").status_code == 200
    for path in ("/warehouse/qa", "/warehouse/calls/c1"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.get(path, headers=AUTH).status_code == 200


def test_a_short_token_is_refused(wh: LocalWarehouse) -> None:
    with pytest.raises(ValueError, match="at least 32"):
        create_app(wh, "short")


def test_it_is_read_only(wh: LocalWarehouse) -> None:
    client = TestClient(create_app(wh, TOKEN))
    for method in ("post", "put", "delete"):
        assert getattr(client, method)("/warehouse/calls/c1", headers=AUTH).status_code == 405


def test_a_call_comes_with_its_checklist_text(wh: LocalWarehouse) -> None:
    body = TestClient(create_app(wh, TOKEN)).get("/warehouse/calls/c1", headers=AUTH).json()
    assert body["summary"]["intent"] == "book" and body["qa"]["score"] == 0.5
    [verified, read_back, emergency] = body["qa"]["checks"]
    assert verified["result"] == "pass"
    assert read_back["result"] == "fail" and "read the appointment" in read_back["check"]
    assert emergency["result"] == "n/a"
    assert body["followup"]["status"] == "draft"


def test_an_unanalysed_call_is_404(wh: LocalWarehouse) -> None:
    r = TestClient(create_app(wh, TOKEN)).get("/warehouse/calls/nope", headers=AUTH)
    assert r.status_code == 404 and "Not analysed yet" in r.json()["detail"]


def test_the_qa_overview_lists_every_checklist_item_per_customer(wh: LocalWarehouse) -> None:
    body = TestClient(create_app(wh, TOKEN)).get("/warehouse/qa", headers=AUTH).json()
    by_id = {c["customer_id"]: c for c in body}
    assert set(by_id) == {"clinic-demo", "it-helpdesk-demo"}
    clinic = {c["check_id"]: c for c in by_id["clinic-demo"]["checks"]}
    assert by_id["clinic-demo"]["calls"] == 2
    assert clinic["read_back"]["fail_rate"] == 0.5 and clinic["read_back"]["failed"] == 1
    assert clinic["emergency_handled"]["fail_rate"] is None  # never applied
    assert clinic["no_pii_leaked"]["applicable"] == 0  # in the checklist, not in these calls
    helpdesk = by_id["it-helpdesk-demo"]
    assert helpdesk["calls"] == 0 and len(helpdesk["checks"]) == 5


def test_an_empty_warehouse_still_answers(tmp_path: Path) -> None:
    client = TestClient(create_app(LocalWarehouse(tmp_path / "none.duckdb"), TOKEN))
    body = client.get("/warehouse/qa", headers=AUTH).json()
    assert {c["calls"] for c in body} == {0}
    assert {c["contradicted"] for c in body} == {0}
    assert [c["guardrail"] for c in body] == [{}, {}]
    assert {c["loaded_calls"] for c in body} == {0}


def test_contradiction_flags_come_with_the_call_and_count_on_the_overview(
    wh: LocalWarehouse,
) -> None:
    wh.load(flagged("c3"))
    client = TestClient(create_app(wh, TOKEN))
    flagged_call = client.get("/warehouse/calls/c3", headers=AUTH).json()
    assert flagged_call["summary"]["contradictions"] == FLAGS
    clean_call = client.get("/warehouse/calls/c1", headers=AUTH).json()
    assert clean_call["summary"]["contradictions"] == []
    by_id = {c["customer_id"]: c for c in client.get("/warehouse/qa", headers=AUTH).json()}
    assert by_id["clinic-demo"]["contradicted"] == 1
    assert by_id["it-helpdesk-demo"]["contradicted"] == 0


def test_outside_development_the_dev_token_is_refused(tmp_path: Path) -> None:
    from postcall.api import DEV_TOKEN, app_from_env

    path = str(tmp_path / "wh.duckdb")
    for token in ("", DEV_TOKEN):
        with pytest.raises(ValueError, match="your own token"):
            app_from_env({"ADMIN_TOKEN": token, "WAREHOUSE_PATH": path})
    app_from_env({"ADMIN_TOKEN": "x" * 40, "WAREHOUSE_PATH": path})
    app_from_env({"RINGLEADER_ENV": "development", "WAREHOUSE_PATH": path})


def test_guardrail_events_come_with_the_call_and_count_on_the_overview(
    wh: LocalWarehouse,
) -> None:
    api = TestClient(create_app(wh, TOKEN))
    call = api.get("/warehouse/calls/c1", headers=AUTH).json()
    assert call["guardrail"] == {"reasoning_leak": 1, "repeated_question": 1}
    by_id = {c["customer_id"]: c for c in api.get("/warehouse/qa", headers=AUTH).json()}
    clinic = by_id["clinic-demo"]
    assert clinic["loaded_calls"] == 2
    assert clinic["guardrail"] == {
        "reasoning_leak": {"events": 2, "calls": 2},
        "repeated_question": {"events": 2, "calls": 2},
    }
    assert by_id["it-helpdesk-demo"]["guardrail"] == {}
