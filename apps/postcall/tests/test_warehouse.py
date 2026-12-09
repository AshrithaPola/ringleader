"""The warehouse sinks (D36): DuckDB for real, Snowflake with a mocked connector only."""

import json
import re
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import duckdb
import pytest
import yaml

from postcall.warehouse import TABLES, sink_for
from postcall.warehouse import local as local_mod
from postcall.warehouse.local import DUCK_TYPES, LocalWarehouse
from postcall.warehouse.snowflake import SnowflakeWarehouse
from postcall.warehouse.tables import CallLoad, CallRow, GuardrailRow, ToolRow, TurnRow, rows
from postcall_models import CrewResult
from voice_runtime.config import load_deployment
from voice_runtime.config.models import SnowflakeWarehouseConfig

ROOT = Path(__file__).resolve().parents[3]
SNOWFLAKE = ROOT / "infra/snowflake"
T0 = datetime(2026, 3, 2, 15, 0, tzinfo=UTC)


def result(call_id: str, customer: str, checks: dict[str, str]) -> CrewResult:
    return CrewResult.model_validate(
        {
            "call_id": call_id, "customer_id": customer, "crew_version": "crew-1",
            "summary": {"intent": "book", "outcome": "booked", "resolved": True,
                        "escalation_reason": None, "sentiment": "positive",
                        "summary": "Booked a checkup."},
            "qa": {"checks": [{"id": k, "result": v, "evidence": "[2]"} for k, v in checks.items()]},
            "followup": {"channel": "sms", "subject": None, "body": "You're booked, [NAME]."},
            "usage": {"model": "anthropic/claude-haiku-5-5", "input_tokens": 3600,
                      "output_tokens": 450, "requests": 3, "usd": 0.000585,
                      "source": "provider"},
        }
    )  # fmt: skip


def call_load(
    call_id: str = "c1", customer: str = "clinic-demo", checks: dict[str, str] | None = None
) -> CallLoad:
    checks = (
        {"verified": "pass", "read_back": "fail", "emergency": "n/a"} if checks is None else checks
    )
    return CallLoad(
        call=CallRow(
            call_id=call_id, customer_id=customer, channel="phone", started_at=T0,
            ended_at=T0 + timedelta(seconds=95), trace_id="ab" * 16,
        ),
        turns=[
            TurnRow(seq=0, role="agent", text="Hello", spoken_at=T0),
            TurnRow(seq=1, role="caller", text="I'm [NAME].", spoken_at=T0),
        ],
        tool_events=[ToolRow(tool="verify_caller", outcome="ok", at=T0)],
        guardrail_events=[
            GuardrailRow(turn_seq=0, kind="reasoning_leak", reason="reasoning_stripped", at=T0),
            GuardrailRow(turn_seq=0, kind="repeated_question", reason="asked_already", at=T0),
        ],
        result=result(call_id, customer, checks) if checks else None,
        loaded_at=T0 + timedelta(minutes=1),
    )  # fmt: skip


@pytest.fixture
def wh(tmp_path: Path) -> LocalWarehouse:
    return LocalWarehouse(tmp_path / "w.duckdb")


def counts(wh: LocalWarehouse) -> dict[str, int]:
    return {t: wh.count(t) for t in TABLES}


def test_a_call_loads_into_every_table(wh: LocalWarehouse) -> None:
    wh.load(call_load())
    assert counts(wh) == {
        "RAW.CALLS": 1, "RAW.TRANSCRIPT_TURNS": 2, "RAW.TOOL_EVENTS": 1,
        "RAW.GUARDRAIL_EVENTS": 2, "CURATED.CALL_SUMMARIES": 1, "CURATED.QA_SCORES": 1, "CURATED.QA_CHECKS": 3,
        "CURATED.FOLLOWUP_DRAFTS": 1,
    }  # fmt: skip


def test_loading_the_same_call_again_never_duplicates(wh: LocalWarehouse) -> None:
    wh.load(call_load())
    first = counts(wh)
    wh.load(call_load())
    wh.load(call_load())
    assert counts(wh) == first


def test_a_reload_replaces_the_calls_rows_and_leaves_other_calls_alone(wh: LocalWarehouse) -> None:
    wh.load(call_load("c1"))
    wh.load(call_load("c2"))
    wh.load(call_load("c1", checks={"verified": "pass"}))
    a = wh.call_analysis("c1")
    assert a is not None and [c["check_id"] for c in a["qa"]["checks"]] == ["verified"]
    assert wh.count("CURATED.QA_CHECKS") == 1 + 3


def test_a_call_without_crew_results_loads_raw_rows_only(wh: LocalWarehouse) -> None:
    wh.load(call_load(checks={}))
    assert wh.count("RAW.CALLS") == 1 and wh.count("CURATED.CALL_SUMMARIES") == 0
    assert wh.call_analysis("c1") is None


def test_a_failed_load_rolls_back_completely(
    wh: LocalWarehouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    wh.load(call_load())
    before = counts(wh)

    def broken(load: CallLoad) -> dict[str, list[tuple[object, ...]]]:
        out = rows(load)
        out["CURATED.FOLLOWUP_DRAFTS"] = [("too", "few")]  # fails on the last table
        return out

    monkeypatch.setattr(local_mod, "rows", broken)
    with pytest.raises(duckdb.Error):
        wh.load(call_load())
    assert counts(wh) == before


def test_the_analysis_and_the_qa_overview_read_back(wh: LocalWarehouse) -> None:
    wh.load(call_load("c1", "clinic-demo", {"verified": "pass", "read_back": "fail"}))
    wh.load(call_load("c2", "clinic-demo", {"verified": "pass", "read_back": "pass"}))
    wh.load(call_load("c3", "it-helpdesk-demo", {"verified": "fail", "read_back": "n/a"}))
    a = wh.call_analysis("c1")
    assert a is not None
    assert a["summary"]["intent"] == "book" and a["summary"]["cost_usd"] == pytest.approx(0.000585)
    assert a["qa"]["score"] == 0.5 and a["qa"]["checks_failed"] == 1
    assert a["followup"] == {"channel": "sms", "subject": None, "body": "You're booked, [NAME].",
                             "status": "draft"}  # fmt: skip
    overview = {(r["customer_id"], r["check_id"]): r for r in wh.qa_overview()}
    assert overview["clinic-demo", "read_back"]["fail_rate"] == 0.5
    assert overview["clinic-demo", "verified"]["fail_rate"] == 0.0
    assert overview["it-helpdesk-demo", "verified"]["fail_rate"] == 1.0
    na = overview["it-helpdesk-demo", "read_back"]
    assert (na["applicable"], na["not_applicable"], na["fail_rate"]) == (0, 1, None)


FLAGS = ["summary.outcome says booked, but no tool that backs it succeeded"]


def flagged(call_id: str, customer: str = "clinic-demo") -> CallLoad:
    load = call_load(call_id, customer)
    assert load.result is not None
    load.result.grounding.contradictions = list(FLAGS)
    return load


def test_contradictions_are_a_column_read_back_with_the_analysis(wh: LocalWarehouse) -> None:
    wh.load(flagged("c1"))
    wh.load(call_load("c2"))
    a1, a2 = wh.call_analysis("c1"), wh.call_analysis("c2")
    assert a1 is not None and a1["summary"]["contradictions"] == FLAGS
    assert a2 is not None and a2["summary"]["contradictions"] == []
    stored = wh._query("select CONTRADICTIONS from CURATED.CALL_SUMMARIES order by CALL_ID")
    assert [r["contradictions"] for r in stored] == [json.dumps(FLAGS), "[]"]


def test_contradicted_calls_are_counted_per_customer(wh: LocalWarehouse) -> None:
    wh.load(flagged("c1"))
    wh.load(flagged("c2"))
    wh.load(call_load("c3"))
    wh.load(call_load("h1", "it-helpdesk-demo"))
    assert wh.contradiction_counts() == [
        {"customer_id": "clinic-demo", "analysed": 3, "contradicted": 2},
        {"customer_id": "it-helpdesk-demo", "analysed": 1, "contradicted": 0},
    ]


def test_a_file_made_before_the_column_gets_it_and_old_rows_read_as_none(
    wh: LocalWarehouse,
) -> None:
    old = [(c, k) for c, k in TABLES["CURATED.CALL_SUMMARIES"] if c != "CONTRADICTIONS"]
    with duckdb.connect(str(wh.path)) as conn:
        conn.execute("create schema CURATED")
        body = ", ".join(f"{c} {DUCK_TYPES[k]}" for c, k in old)
        conn.execute(f"create table CURATED.CALL_SUMMARIES ({body})")
        conn.execute(
            "insert into CURATED.CALL_SUMMARIES (CALL_ID, CUSTOMER_ID, SUMMARY) "
            "values ('old', 'clinic-demo', 'Booked.')"
        )
    wh.load(flagged("new"))  # ensure_schema adds the column; the load uses it
    assert wh.contradiction_counts() == [
        {"customer_id": "clinic-demo", "analysed": 2, "contradicted": 1}
    ]
    a = wh.call_analysis("old")
    assert a is not None and a["summary"]["contradictions"] == []


def test_reads_of_a_missing_or_empty_file_are_empty(tmp_path: Path) -> None:
    wh = LocalWarehouse(tmp_path / "none.duckdb")
    assert wh.qa_overview() == [] and wh.call_analysis("c1") is None
    duckdb.connect(str(wh.path)).close()  # exists, no tables
    assert wh.qa_overview() == [] and wh.call_analysis("c1") is None


def test_checks_read_back_in_checklist_order(wh: LocalWarehouse) -> None:
    order = {"z_last_alphabetically": "pass", "a_second": "fail", "m_third": "n/a"}
    wh.load(call_load(checks=order))
    a = wh.call_analysis("c1")
    assert a is not None and [c["check_id"] for c in a["qa"]["checks"]] == list(order)


def test_a_locked_file_is_retried(wh: LocalWarehouse, monkeypatch: pytest.MonkeyPatch) -> None:
    real, tries = duckdb.connect, []

    def flaky(*args: Any, **kwargs: Any) -> duckdb.DuckDBPyConnection:
        tries.append(1)
        if len(tries) < 3:
            raise duckdb.IOException("Could not set lock on file")
        return real(*args, **kwargs)

    monkeypatch.setattr(duckdb, "connect", flaky)
    wh.ensure_schema()
    assert len(tries) == 3


# --- Choosing the sink in config ----------------------------------------------------------


def test_the_sink_comes_from_the_deployment(tmp_path: Path) -> None:
    d = load_deployment(ROOT / "deployments/clinic-demo/deployment.yaml")
    local = sink_for(d, {"WAREHOUSE_PATH": str(tmp_path / "x.duckdb")})
    assert isinstance(local, LocalWarehouse) and local.path == tmp_path / "x.duckdb"
    cfg = SnowflakeWarehouseConfig(sink="snowflake", database="RINGLEADER",
                                   warehouse="RINGLEADER_WH", role="RINGLEADER_LOADER")  # fmt: skip
    snow_d = d.model_copy(update={"post_call": d.post_call.model_copy(update={"warehouse": cfg})})
    env = {"SNOWFLAKE_ACCOUNT": "org-acct", "SNOWFLAKE_USER": "RINGLEADER_LOADER",
           "SNOWFLAKE_PRIVATE_KEY_PATH": "/keys/rsa_key.p8"}  # fmt: skip
    snow = sink_for(snow_d, env)
    assert isinstance(snow, SnowflakeWarehouse) and snow.role == "RINGLEADER_LOADER"
    with pytest.raises(ValueError, match="missing settings SNOWFLAKE_PRIVATE_KEY_PATH"):
        sink_for(snow_d, {k: v for k, v in env.items() if "KEY" not in k})


def test_both_demo_deployments_use_the_local_sink() -> None:
    for p in sorted(ROOT.glob("deployments/*/deployment.yaml")):
        assert load_deployment(p).post_call.warehouse.sink == "local"


# --- Snowflake, mocked: never connects ------------------------------------------------------


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a test tried to open a network connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)


def snowflake(connect: MagicMock, passphrase: str | None = "pw") -> SnowflakeWarehouse:
    return SnowflakeWarehouse(
        account="org-acct", user="RINGLEADER_LOADER", private_key_path="/keys/rsa_key.p8",
        database="RINGLEADER", warehouse="RINGLEADER_WH", role="RINGLEADER_LOADER",
        passphrase=passphrase, connect=connect,
    )  # fmt: skip


def test_snowflake_signs_in_with_a_key_pair(no_network: None) -> None:
    connect = MagicMock()
    snowflake(connect).load(call_load())
    kwargs = connect.call_args.kwargs
    assert kwargs["authenticator"] == "SNOWFLAKE_JWT"
    assert kwargs["private_key_file"] == "/keys/rsa_key.p8"
    assert kwargs["private_key_password"] == "pw"
    assert "password" not in kwargs
    assert (kwargs["database"], kwargs["warehouse"], kwargs["role"]) == (
        "RINGLEADER", "RINGLEADER_WH", "RINGLEADER_LOADER",
    )  # fmt: skip
    assert "private_key_password" not in snowflake(MagicMock(), None).connect_args()


def test_snowflake_replaces_the_call_in_one_transaction(no_network: None) -> None:
    connect = MagicMock()
    conn = connect.return_value
    cur = conn.cursor.return_value.__enter__.return_value
    snowflake(connect).load(call_load())
    executed = [c.args[0] for c in cur.execute.call_args_list]
    assert executed[0] == "begin"
    assert executed[1:] == [f"delete from {t} where CALL_ID = %s" for t in TABLES]
    inserted = {c.args[0].split()[2]: c.args[1] for c in cur.executemany.call_args_list}
    assert set(inserted) == set(TABLES)
    assert len(inserted["CURATED.QA_CHECKS"]) == 3
    assert all("%s" in c.args[0] and "?" not in c.args[0] for c in cur.executemany.call_args_list)
    conn.commit.assert_called_once()
    conn.rollback.assert_not_called()
    conn.close.assert_called_once()


def test_snowflake_rolls_back_on_error(no_network: None) -> None:
    connect = MagicMock()
    conn = connect.return_value
    conn.cursor.return_value.__enter__.return_value.executemany.side_effect = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        snowflake(connect).load(call_load())
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()
    conn.close.assert_called_once()


def test_snowflake_ensure_schema_only_checks_the_tables_and_columns(no_network: None) -> None:
    connect = MagicMock()
    cur = connect.return_value.cursor.return_value.__enter__.return_value
    snowflake(connect).ensure_schema()
    assert [c.args[0] for c in cur.execute.call_args_list] == [
        f"select {', '.join(c for c, _ in cols)} from {t} limit 0" for t, cols in TABLES.items()
    ]
    assert "CONTRADICTIONS from CURATED.CALL_SUMMARIES" in cur.execute.call_args_list[4].args[0]


def test_the_snowflake_ddl_adds_later_columns_to_existing_tables() -> None:
    sql = (SNOWFLAKE / "01_tables.sql").read_text()
    assert (
        "alter table CURATED.CALL_SUMMARIES add column if not exists CONTRADICTIONS varchar;" in sql
    )


# --- The Snowflake files match the code --------------------------------------------------

SF_TYPES = {"text": "varchar", "int": "number(38,0)", "float": "float", "bool": "boolean",
            "ts": "timestamp_tz"}  # fmt: skip


def test_the_snowflake_ddl_declares_exactly_the_warehouse_tables() -> None:
    sql = (SNOWFLAKE / "01_tables.sql").read_text()
    found = {
        name: [tuple(line.split()) for line in body.strip().rstrip(",").split(",\n")]
        for name, body in re.findall(r"create table if not exists (\S+) \((.*?)\n\)", sql, re.S)
    }
    want = {t: [(c, SF_TYPES[k]) for c, k in cols] for t, cols in TABLES.items()}
    assert found == want


def test_the_setup_uses_key_pair_auth_and_least_privilege() -> None:
    sql = (SNOWFLAKE / "00_setup.sql").read_text().lower()
    assert "rsa_public_key" in sql and "type = service" in sql and "password =" not in sql
    assert "grant select, insert, delete on future tables" in sql
    assert "snowflake.cortex_user" in sql


def _semantic() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((SNOWFLAKE / "semantic_model.yaml").read_text())
    return data


def test_the_semantic_view_sql_embeds_the_yaml_verbatim() -> None:
    sql = (SNOWFLAKE / "03_semantic_view.sql").read_text()
    embedded = re.search(r"\$\$\n(.*)\$\$", sql, re.S)
    assert embedded and embedded.group(1) == (SNOWFLAKE / "semantic_model.yaml").read_text()
    assert "SYSTEM$CREATE_SEMANTIC_VIEW_FROM_YAML(\n  'RINGLEADER.CURATED'" in sql


def test_the_semantic_model_only_names_real_tables_and_columns() -> None:
    model = _semantic()
    logical = {}
    for t in model["tables"]:
        b = t["base_table"]
        table = f"{b['schema']}.{b['table']}"
        assert b["database"] == "RINGLEADER" and table in TABLES, table
        cols = {c for c, _ in TABLES[table]}
        for kind in ("dimensions", "time_dimensions", "facts"):
            for col in t.get(kind, []):
                assert col["expr"] in cols, f"{table}.{col['expr']}"
        logical[t["name"]] = t
    for r in model["relationships"]:
        assert r["left_table"] in logical and "primary_key" in logical[r["right_table"]]
    for q in model["verified_queries"]:
        assert set(re.findall(r"__(\w+)", q["sql"])) <= set(logical), q["name"]
    assert len([q for q in model["verified_queries"] if q["use_as_onboarding_question"]]) >= 3


def test_the_cortex_examples_only_query_warehouse_tables() -> None:
    sql = (SNOWFLAKE / "02_cortex_examples.sql").read_text()
    named = set(re.findall(r"\b((?:RAW|CURATED)\.[A-Z_]+)\b", sql))
    assert named and named <= set(TABLES)
    for fn in ("AI_CLASSIFY(", "AI_SENTIMENT(", "AI_AGG(", "AI_SUMMARIZE_AGG("):
        assert fn in sql


# -- guardrail events (D70) -------------------------------------------------------------------


def test_guardrail_events_are_counted_per_call_and_per_customer(wh: LocalWarehouse) -> None:
    wh.load(call_load("c1"))
    wh.load(call_load("c2", checks={}))  # not analysed: its events still count
    two = call_load("c3", customer="it-helpdesk-demo")
    two.guardrail_events = [GuardrailRow(turn_seq=2, kind="action", reason="no_tool_result", at=T0)]
    wh.load(two)
    assert wh.guardrail_counts("c1") == {"reasoning_leak": 1, "repeated_question": 1}
    analysed = wh.call_analysis("c1")
    assert analysed is not None
    assert analysed["guardrail"] == {"reasoning_leak": 1, "repeated_question": 1}
    by = {
        (r["customer_id"], r["kind"]): (r["events"], r["calls"]) for r in wh.guardrail_by_customer()
    }
    assert by == {
        ("clinic-demo", "reasoning_leak"): (2, 2),
        ("clinic-demo", "repeated_question"): (2, 2),
        ("it-helpdesk-demo", "action"): (1, 1),
    }
    calls = {r["customer_id"]: r["calls"] for r in wh.call_counts()}
    assert calls == {"clinic-demo": 2, "it-helpdesk-demo": 1}


def test_a_reload_replaces_the_calls_guardrail_events(wh: LocalWarehouse) -> None:
    wh.load(call_load("c1"))
    again = call_load("c1")
    again.guardrail_events = []
    wh.load(again)
    assert wh.guardrail_counts("c1") == {}
    assert wh.guardrail_by_customer() == []


def test_no_guardrail_events_without_a_warehouse(tmp_path: Path) -> None:
    empty = LocalWarehouse(tmp_path / "none.duckdb")
    assert empty.guardrail_counts("c1") == {} and empty.guardrail_by_customer() == []


def test_every_string_literal_in_the_snowflake_sql_is_closed() -> None:
    # An apostrophe inside a comment ('The crew's ...') ended the string early, so
    # 01_tables.sql failed on a real account. Strip $$ blocks and -- comments, then the
    # quotes that remain ('' is an escaped one) must pair up.
    for path in sorted(SNOWFLAKE.glob("*.sql")):
        sql = re.sub(r"\$\$.*?\$\$", "", path.read_text(), flags=re.S)
        for n, line in enumerate(sql.splitlines(), 1):
            code = line.split("--", 1)[0] if "'" not in line.split("--", 1)[0] else line
            if code.lstrip().startswith("--"):
                continue
            assert code.replace("''", "").count("'") % 2 == 0, f"{path.name}:{n}: {line}"
