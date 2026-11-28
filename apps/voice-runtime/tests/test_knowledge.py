"""Knowledge retrieval (D40): docs, structure-aware chunks, labeled accuracy per customer,
versioned indexing into pgvector, the search tool in the graph, and cross-customer isolation
through the real gateway.

The accuracy tests use the real local model (bge-small-en-v1.5, downloaded once into
~/.cache/ringleader/fastembed). Everything else uses HashEmbedder, which needs no model.
"""

import asyncio
import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
import test_flows
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from test_flows import HAPPY_BOOKING, Action, Call, FakeGateway
from test_gateway_contract import HELPDESK_LOCAL_DEFAULT

from voice_runtime import flows as flows_module
from voice_runtime.config import DeploymentConfigError, load_deployment
from voice_runtime.gateway import GatewayClient, GatewaySettings
from voice_runtime.knowledge import (
    EMBEDDING_DIM,
    HashEmbedder,
    KnowledgeDocError,
    chunk_doc,
    index_docs,
    labeled_accuracy,
    load_docs,
    load_labeled,
    local_embedder,
    parse_doc,
)
from voice_runtime.tools import llm_parameters

ROOT = Path(__file__).resolve().parents[3]
DEPLOYMENTS = {p.parent.name: p for p in sorted(ROOT.glob("deployments/*/deployment.yaml"))}

DOC = """---
doc_id: house-rules
title: House rules
version: 1
effective: 2026-11-28
---
<!-- a comment that must not be indexed -->
# House rules

## Parking

Free parking behind the building.

## Visits

### Before you come

Bring your card.

### On the day

Arrive early.

Second paragraph of the day.
"""


def write(tmp: Path, name: str, text: str) -> Path:
    path = tmp / name
    path.write_text(text)
    return path


# -- documents and chunks --------------------------------------------------------------------


def test_chunks_follow_the_document_structure(tmp_path: Path) -> None:
    doc = parse_doc(write(tmp_path, "rules.md", DOC), "acme")
    assert [(c.section, c.slug) for c in doc.chunks] == [
        ("Parking", "parking"),
        ("Visits > Before you come", "before-you-come"),
        ("Visits > On the day", "on-the-day"),
    ]  # "## Visits" has no text of its own, so it isn't a chunk
    assert doc.chunks[2].text == "Arrive early.\n\nSecond paragraph of the day."
    assert doc.chunks[0].chunk_id == "acme/house-rules@v1#parking"
    assert doc.chunks[0].label == "house-rules#parking"
    assert "comment" not in " ".join(c.text for c in doc.chunks)
    # The heading path is embedded with the text, so a short answer keeps its topic.
    assert doc.chunks[1].embedding_text() == "Visits > Before you come\nBring your card."


def test_a_long_section_splits_between_paragraphs_never_inside_one(tmp_path: Path) -> None:
    paragraphs = [" ".join([f"w{i}"] * 50) for i in range(4)]  # 4 x 50 words
    body = DOC.split("# House rules")[0] + "## Long\n\n" + "\n\n".join(paragraphs) + "\n"
    chunks = parse_doc(write(tmp_path, "long.md", body), "acme").chunks
    assert [c.slug for c in chunks] == ["long", "long-2"]
    assert [c.text.count("\n\n") + 1 for c in chunks] == [2, 2]  # whole paragraphs, <= 120 words
    assert all(p in "".join(c.text for c in chunks) for p in paragraphs)


def test_chunk_ids_are_stable_across_runs(tmp_path: Path) -> None:
    path = write(tmp_path, "rules.md", DOC)
    first, second = parse_doc(path, "acme"), parse_doc(path, "acme")
    assert [c.chunk_id for c in first.chunks] == [c.chunk_id for c in chunk_doc(second)]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda s: s.replace("version: 1\n", ""), "missing version"),
        (lambda s: s.replace("version: 1", "version: one"), "positive integer"),
        (lambda s: s.replace("doc_id: house-rules", "doc_id: House Rules"), "lowercase"),
        (lambda s: s.split("---\n", 2)[2], "no front matter"),
        (lambda s: s.split("# House rules")[0], "no '##' sections"),
    ],
)
def test_bad_docs_are_refused(tmp_path: Path, change: Any, message: str) -> None:
    with pytest.raises(KnowledgeDocError, match=message):
        parse_doc(write(tmp_path, "bad.md", change(DOC)), "acme")


def test_every_demo_doc_parses_and_every_label_names_a_real_chunk() -> None:
    for name, path in DEPLOYMENTS.items():
        d = load_deployment(path)
        assert d.knowledge and d.knowledge.docs and d.knowledge.labeled_set, name
        docs = load_docs(path, d.customer.id, d.knowledge.docs)
        labels = {c.label for doc in docs for c in doc.chunks}
        labeled = load_labeled(Path(d.knowledge.labeled_set))
        assert len(labeled) >= 12, f"{name}: a labeled set needs a dozen questions or more"
        assert {item.expected for item in labeled} <= labels, name


# -- deployment config ----------------------------------------------------------------------


def _with(tmp_path: Path, edit: Any) -> Path:
    clinic = DEPLOYMENTS["clinic-demo"]
    (tmp_path / "knowledge").symlink_to(clinic.parent / "knowledge")
    return write(tmp_path, "deployment.yaml", edit(clinic.read_text()))


def test_doc_paths_resolve_relative_to_the_deployment() -> None:
    d = load_deployment(DEPLOYMENTS["clinic-demo"])
    assert d.knowledge and d.knowledge.docs
    assert all(Path(p).is_absolute() and Path(p).is_file() for p in d.knowledge.docs)


@pytest.mark.parametrize(
    ("edit", "problem"),
    [
        (lambda s: s.replace("    - search_knowledge\n", ""), "add search_knowledge"),
        (lambda s: s.replace("knowledge/policies.md", "knowledge/missing.md"), "knowledge.docs"),
        (lambda s: s.replace("labeled_set: knowledge/labeled.yaml", "labeled_set: nope.yaml"),
         "no file nope.yaml"),
        (lambda s: s.replace("tools: [verify_caller]", "tools: [verify_caller, search_knowledge]"),
         "available in every node"),
    ],
)  # fmt: skip
def test_knowledge_config_is_checked(tmp_path: Path, edit: Any, problem: str) -> None:
    with pytest.raises(DeploymentConfigError, match=problem):
        load_deployment(_with(tmp_path, edit))


def test_the_llm_never_sees_the_embedding_fields() -> None:
    _, properties, required = llm_parameters("search_knowledge")
    assert "query" in properties and "query" in required
    assert not {"query_embedding", "embedding_model"} & (set(properties) | set(required))


# -- retrieval accuracy (the real local model) ------------------------------------------------

# Measured when the sets were written: clinic 88% / 94%, helpdesk 93% / 100% (D40).
MIN_TOP1, MIN_TOP3 = 0.8, 0.9


@pytest.mark.parametrize("name", sorted(DEPLOYMENTS))
def test_retrieval_accuracy_on_the_labeled_set(name: str) -> None:
    d = load_deployment(DEPLOYMENTS[name])
    assert d.knowledge and d.knowledge.docs and d.knowledge.labeled_set
    docs = load_docs(DEPLOYMENTS[name], d.customer.id, d.knowledge.docs)
    labeled = load_labeled(Path(d.knowledge.labeled_set))
    top1, top3, misses = labeled_accuracy(docs, labeled, local_embedder())
    assert top1 >= MIN_TOP1 and top3 >= MIN_TOP3, f"{name}: {top1:.0%}/{top3:.0%}, {misses}"


# -- indexing into pgvector ------------------------------------------------------------------


@pytest.fixture
def dsn() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.fail("DATABASE_URL not set; run via `make test` after `make up && make seed`")
    return url


@pytest.fixture
def tenant(dsn: str) -> Iterator[str]:
    customer = f"kb-test-{uuid.uuid4().hex[:8]}"
    yield customer
    with psycopg.connect(dsn) as conn:
        conn.execute("delete from knowledge_docs where customer_id = %s", (customer,))


def _rows(dsn: str, customer: str) -> list[tuple[Any, ...]]:
    with psycopg.connect(dsn) as conn:
        return conn.execute(
            "select d.doc_id, d.version, d.active, count(c.chunk_id) from knowledge_docs d"
            " left join knowledge_chunks c on c.customer_id = d.customer_id"
            "  and c.doc_id = d.doc_id and c.doc_version = d.version"
            " where d.customer_id = %s group by 1, 2, 3 order by 1, 2",
            (customer,),
        ).fetchall()


@pytest.mark.db
def test_indexing_is_versioned_and_idempotent(dsn: str, tenant: str, tmp_path: Path) -> None:
    embedder = HashEmbedder()
    v1 = parse_doc(write(tmp_path, "rules.md", DOC), tenant)
    report = index_docs(dsn, tenant, [v1], embedder)
    assert report.indexed == [f"{tenant}/house-rules@v1"]
    assert _rows(dsn, tenant) == [("house-rules", 1, True, 3)]

    assert index_docs(dsn, tenant, [v1], embedder).unchanged == [f"{tenant}/house-rules@v1"]

    edited = DOC.replace("Arrive early.", "Arrive ten minutes early.")
    with pytest.raises(KnowledgeDocError, match="bump `version`"):
        index_docs(dsn, tenant, [parse_doc(write(tmp_path, "rules.md", edited), tenant)], embedder)

    v2 = parse_doc(write(tmp_path, "rules.md", edited.replace("version: 1", "version: 2")), tenant)
    index_docs(dsn, tenant, [v2], embedder)
    # The old version stays for audit (a past call's citation still resolves), inactive.
    assert _rows(dsn, tenant) == [("house-rules", 1, False, 3), ("house-rules", 2, True, 3)]

    with pytest.raises(KnowledgeDocError, match="already active"):
        index_docs(dsn, tenant, [v1], embedder)

    assert index_docs(dsn, tenant, [], embedder).retired == [f"{tenant}/house-rules@v2"]
    assert all(not active for _, _, active, _ in _rows(dsn, tenant))


@pytest.mark.db
def test_a_new_embedding_model_reembeds(dsn: str, tenant: str, tmp_path: Path) -> None:
    class OtherModel(HashEmbedder):
        model_name = "hash-bow-384-other"

    doc = parse_doc(write(tmp_path, "rules.md", DOC), tenant)
    index_docs(dsn, tenant, [doc], HashEmbedder())
    assert index_docs(dsn, tenant, [doc], OtherModel()).indexed == [f"{tenant}/house-rules@v1"]
    with psycopg.connect(dsn) as conn:
        models = conn.execute(
            "select distinct embedding_model from knowledge_chunks where customer_id = %s",
            (tenant,),
        ).fetchall()
    assert models == [("hash-bow-384-other",)]


# -- the search tool in a call ----------------------------------------------------------------


CHUNK = {
    "chunk_id": "clinic-demo/policies@v1#late-cancellation-and-no-show-fee",
    "doc_id": "policies",
    "doc_version": 1,
    "section": "Cancellations and missed appointments > Late cancellation and no-show fee",
    "text": "Late cancellations or no-shows may be charged a 40 dollar fee.",
    "score": 0.82,
}


@pytest.fixture
def hashed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flows_module, "local_embedder", HashEmbedder)


@pytest.mark.usefixtures("hashed")
def test_search_embeds_in_the_runtime_and_backs_the_answer(spans: InMemorySpanExporter) -> None:
    gateway = FakeGateway(search_knowledge=[(200, {"chunks": [CHUNK]})])
    script: dict[str, list[Action]] = {
        "greet": [("call", "search_knowledge", {"query": "missed appointment fee"})]
    }
    call = Call(script, gateway).run("Is there a fee if I miss it?")
    [body] = [b for t, b in gateway.calls if t == "search_knowledge"]
    assert body["query"] == "missed appointment fee"
    assert len(body["query_embedding"]) == EMBEDDING_DIM  # made here, never by the LLM
    assert body["embedding_model"] == HashEmbedder.model_name
    # The passage is now approved knowledge for the output guardrail (D39).
    assert call.flow.evidence.knowledge_passages[-1] == CHUNK["text"]
    [span] = [s for s in spans.get_finished_spans() if s.name == "knowledge.retrieve"]
    attrs = span.attributes or {}
    assert attrs["knowledge.chunk_ids"] == CHUNK["chunk_id"]
    assert attrs["knowledge.budget_ms"] == 150
    assert attrs["knowledge.within_budget"] is True
    assert {"knowledge.embed", "tool search_knowledge"} <= {
        s.name for s in spans.get_finished_spans()
    }
    assert "40 dollar" not in repr(attrs)  # ids and timings only, never text


@pytest.mark.usefixtures("hashed")
def test_cited_chunks_are_noted_for_the_answering_turn() -> None:
    gateway = FakeGateway(search_knowledge=[(200, {"chunks": [CHUNK]})])
    script: dict[str, list[Action]] = {"greet": [("call", "search_knowledge", {"query": "fee"})]}
    call = Call(script, gateway)
    notes: list[tuple[str, Any]] = []
    call.flow.on_note = lambda key, value: notes.append((key, value))
    call.run("Is there a fee?")
    assert notes == [("knowledge", {"chunk_id": CHUNK["chunk_id"], "score": 0.82})]


@pytest.mark.usefixtures("hashed")
def test_search_is_available_mid_flow_and_keeps_the_node() -> None:
    script: dict[str, list[Action]] = {
        **HAPPY_BOOKING,
        "request": [("call", "search_knowledge", {"query": "parking"}), ("call", "book", {})],
    }
    gateway = FakeGateway(search_knowledge=[(200, {"chunks": [CHUNK]})])
    call = Call(script, gateway).run("Book me in.", "Yes, that's right.")
    assert call.nodes() == [
        "greet", "verify", "request", "offer_slots", "confirm_booking", "wrap_up"
    ]  # fmt: skip
    assert gateway.tools_called() == [
        "verify_caller", "search_knowledge", "search_open_slots", "book_appointment"
    ]  # fmt: skip


def _flow(gateway: FakeGateway) -> Any:
    client = GatewayClient(
        GatewaySettings("http://gateway.test", "t" * 32), str(uuid.uuid4()),
        http=test_flows.httpx.AsyncClient(transport=test_flows.httpx.MockTransport(gateway)),
    )  # fmt: skip
    return flows_module.flow_for(test_flows.CLINIC, client, embedder=HashEmbedder())


def test_nothing_found_says_so_and_cites_nothing() -> None:
    flow = _flow(FakeGateway(search_knowledge=[(200, {"chunks": []})]))
    notes: list[Any] = []
    flow.on_note = lambda *a: notes.append(a)
    result, node = asyncio.run(flow._search_handler({"query": "can I bring my dog"}, None))
    assert result == {"passages": [], "note": "Nothing in the knowledge base answers this."}
    assert node is None and notes == []


def test_a_gateway_error_is_passed_on_and_backs_nothing() -> None:
    flow = _flow(FakeGateway(search_knowledge=[(503, {"error": "x", "message": "y"})] * 2))
    before = list(flow.evidence.knowledge_passages)
    result, _ = asyncio.run(flow._search_handler({"query": "parking"}, None))
    assert result["error"] == "unavailable"
    assert flow.evidence.knowledge_passages == before


def test_an_empty_query_is_refused_before_embedding() -> None:
    gateway = FakeGateway()
    result, _ = asyncio.run(_flow(gateway)._search_handler({"query": " "}, None))
    assert "error" in result and gateway.calls == []


# -- isolation through the real gateway -------------------------------------------------------


def _client(customer: str) -> GatewayClient:
    url = os.environ.get("TOOL_GATEWAY_URL", "").rstrip("/")
    token = (
        os.environ.get("TOOL_GATEWAY_TOKEN_IT_HELPDESK_DEMO", HELPDESK_LOCAL_DEFAULT)
        if customer == "it-helpdesk-demo"
        else os.environ.get("TOOL_GATEWAY_TOKEN", "")
    )
    if not url or not token:
        pytest.fail("TOOL_GATEWAY_URL/TOKEN not set; run via `make test` after `make up`")
    return GatewayClient(GatewaySettings(url, token), str(uuid.uuid4()))


def _stored_embedding(dsn: str, chunk_prefix: str) -> list[float]:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "select embedding::text from knowledge_chunks where chunk_id like %s limit 1",
            (chunk_prefix + "%",),
        ).fetchone()
    assert row, f"no indexed chunk {chunk_prefix}*; run make seed (it indexes the docs)"
    return [float(x) for x in row[0].strip("[]").split(",")]


async def _search(customer: str, vector: list[float], k: int = 5) -> list[dict[str, Any]]:
    client = _client(customer)
    try:
        body = {"query": "the question", "query_embedding": vector,
                "embedding_model": local_embedder().model_name, "top_k": k}  # fmt: skip
        result = await client.call("search_knowledge", body)
        chunks: list[dict[str, Any]] = result["chunks"]
        return chunks
    finally:
        await client.aclose()


@pytest.mark.db
@pytest.mark.gateway
@pytest.mark.parametrize(
    ("caller", "other"), [("clinic-demo", "it-helpdesk-demo"), ("it-helpdesk-demo", "clinic-demo")]
)
def test_one_customer_can_never_retrieve_anothers_knowledge(
    dsn: str, caller: str, other: str
) -> None:
    # The other customer's own chunk embedding: the strongest possible match for its text.
    target = _stored_embedding(dsn, f"{other}/")
    chunks = asyncio.run(_search(caller, target))
    assert chunks, "the caller's own docs should still return results"
    assert all(c["chunk_id"].startswith(f"{caller}/") for c in chunks), chunks


@pytest.mark.db
@pytest.mark.gateway
def test_the_real_gateway_finds_the_labeled_chunk() -> None:
    vector = local_embedder().embed_query("is there a charge if I miss my appointment")
    chunks = asyncio.run(_search("clinic-demo", vector, k=3))
    assert chunks[0]["chunk_id"] == CHUNK["chunk_id"]
    assert chunks[0]["score"] > chunks[-1]["score"] or len(chunks) == 1
