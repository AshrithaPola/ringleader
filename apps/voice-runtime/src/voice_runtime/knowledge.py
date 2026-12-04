"""Knowledge docs per deployment: parse, chunk by structure, embed locally (D40).

    python -m voice_runtime.knowledge index deployments/*/deployment.yaml   # into pgvector
    python -m voice_runtime.knowledge eval deployments/*/deployment.yaml    # labeled accuracy

A deployment lists its docs in `knowledge.docs` (paths relative to its deployment.yaml). Each is
Markdown with front matter (`doc_id`, `title`, `version`, `effective`). Chunks follow the
document's structure: one per `##` section, or one per `###` subsection where a section has
them, each carrying its heading path. A section longer than MAX_WORDS is split between
paragraphs, never mid-paragraph. Chunk ids are stable and readable:
`<customer_id>/<doc_id>@v<version>#<section-slug>[-<n>]`, so a transcript can cite one.

Embeddings come from a small local model (fastembed, ONNX, no API). Indexing writes to the
existing Postgres (pgvector); retrieval at call time goes through the tool gateway, which scopes
it by the token's customer (search_knowledge).
"""

import hashlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from functools import cache
from pathlib import Path
from typing import Any, Protocol

import yaml

EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"  # 384 dimensions, ~67 MB, English
EMBEDDING_DIM = 384
# bge-small-en-v1.5's instruction for short queries against passages (from its model card).
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "
CACHE_DIR = Path.home() / ".cache" / "ringleader" / "fastembed"
MAX_WORDS = 120
FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n", re.S)
HEADING = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
COMMENT = re.compile(r"<!--.*?-->", re.S)
REQUIRED_KEYS = ("doc_id", "title", "version", "effective")


class KnowledgeDocError(ValueError):
    pass


@dataclass(frozen=True)
class Chunk:
    customer_id: str
    doc_id: str
    doc_version: int
    section: str  # heading path, e.g. "Cancellations and missed appointments > Cancellation notice"
    slug: str
    ordinal: int  # order within the doc
    text: str

    @property
    def chunk_id(self) -> str:
        return f"{self.customer_id}/{self.doc_id}@v{self.doc_version}#{self.slug}"

    @property
    def label(self) -> str:
        """Version-independent id, as the labeled eval sets name chunks: `<doc_id>#<slug>`."""
        return f"{self.doc_id}#{self.slug}"

    def embedding_text(self) -> str:
        """What gets embedded: the heading path gives a short answer its topic."""
        return f"{self.section}\n{self.text}"


@dataclass
class KnowledgeDoc:
    customer_id: str
    doc_id: str
    title: str
    version: int
    effective: date
    body: str
    sha256: str
    source_path: str
    chunks: list[Chunk] = field(default_factory=list)


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]


def parse_doc(path: Path, customer_id: str) -> KnowledgeDoc:
    raw = path.read_text(encoding="utf-8")
    m = FRONT_MATTER.match(raw)
    if not m:
        raise KnowledgeDocError(f"{path}: no front matter (--- doc_id, title, version ---)")
    meta = yaml.safe_load(m.group(1)) or {}
    missing = [k for k in REQUIRED_KEYS if k not in meta]
    if missing:
        raise KnowledgeDocError(f"{path}: front matter is missing {', '.join(missing)}")
    if not isinstance(meta["version"], int) or meta["version"] < 1:
        raise KnowledgeDocError(f"{path}: version must be a positive integer")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", str(meta["doc_id"])):
        raise KnowledgeDocError(f"{path}: doc_id must be lowercase letters, digits and dashes")
    effective = meta["effective"]
    if not isinstance(effective, date):
        raise KnowledgeDocError(f"{path}: effective must be a date (YYYY-MM-DD)")
    body = raw[m.end() :]
    doc = KnowledgeDoc(
        customer_id=customer_id,
        doc_id=str(meta["doc_id"]),
        title=str(meta["title"]),
        version=meta["version"],
        effective=effective,
        body=body,
        sha256=hashlib.sha256(raw.encode()).hexdigest(),
        source_path=str(path),
    )
    doc.chunks = chunk_doc(doc)
    if not doc.chunks:
        raise KnowledgeDocError(f"{path}: no '##' sections, so nothing to retrieve")
    return doc


def chunk_doc(doc: KnowledgeDoc) -> list[Chunk]:
    """One chunk per `##` section, or per `###` subsection where it has them (D40)."""
    sections: list[tuple[list[str], list[str]]] = []  # (heading path, lines)
    h2: str | None = None
    for line in COMMENT.sub("", doc.body).splitlines():
        heading = HEADING.match(line)
        if heading and len(heading.group(1)) == 2:
            h2 = heading.group(2)
            sections.append(([h2], []))
        elif heading and len(heading.group(1)) == 3 and h2 is not None:
            sections.append(([h2, heading.group(2)], []))
        elif not heading and sections:
            sections[-1][1].append(line)
    chunks: list[Chunk] = []
    seen: dict[str, int] = {}
    for path, lines in sections:
        paragraphs = [" ".join(p.split()) for p in "\n".join(lines).split("\n\n") if p.strip()]
        if not paragraphs:
            continue  # a "##" whose content is all in "###" subsections
        for part in _split(paragraphs):
            base = slugify(path[-1])
            n = seen.get(base, 0)
            seen[base] = n + 1
            chunks.append(
                Chunk(
                    customer_id=doc.customer_id,
                    doc_id=doc.doc_id,
                    doc_version=doc.version,
                    section=" > ".join(path),
                    slug=base if n == 0 else f"{base}-{n + 1}",
                    ordinal=len(chunks),
                    text=part,
                )
            )
    return chunks


def _split(paragraphs: list[str]) -> Iterable[str]:
    """Paragraphs grouped up to MAX_WORDS; a paragraph is never cut."""
    group: list[str] = []
    words = 0
    for p in paragraphs:
        n = len(p.split())
        if group and words + n > MAX_WORDS:
            yield "\n\n".join(group)
            group, words = [], 0
        group.append(p)
        words += n
    if group:
        yield "\n\n".join(group)


def doc_paths(deployment_path: Path, docs: Sequence[str]) -> list[Path]:
    return [(deployment_path.parent / d).resolve() for d in docs]


def load_docs(deployment_path: Path, customer_id: str, docs: Sequence[str]) -> list[KnowledgeDoc]:
    parsed = [parse_doc(p, customer_id) for p in doc_paths(deployment_path, docs)]
    ids = [d.doc_id for d in parsed]
    repeated = sorted({i for i in ids if ids.count(i) > 1})
    if repeated:
        raise KnowledgeDocError(f"{deployment_path}: doc_id repeats: {', '.join(repeated)}")
    return parsed


# -- embeddings ------------------------------------------------------------------------------


class Embedder(Protocol):
    model_name: str

    def embed_query(self, text: str) -> list[float]: ...

    def embed_passages(self, texts: Sequence[str]) -> list[list[float]]: ...


class LocalEmbedder:
    """bge-small-en-v1.5 through fastembed (ONNX on CPU). Loaded once per process (~3 s, the
    first time also a ~67 MB download into CACHE_DIR); a query then takes a few milliseconds."""

    model_name = EMBEDDING_MODEL

    def __init__(self, cache_dir: Path = CACHE_DIR) -> None:
        from fastembed import TextEmbedding  # heavy import, only where embeddings are needed

        self._model = TextEmbedding(EMBEDDING_MODEL, cache_dir=str(cache_dir))

    def embed_query(self, text: str) -> list[float]:
        vector = next(iter(self._model.embed([QUERY_PREFIX + text])))
        return [float(x) for x in vector]

    def embed_passages(self, texts: Sequence[str]) -> list[list[float]]:
        return [[float(x) for x in v] for v in self._model.embed(list(texts))]


class HashEmbedder:
    """A deterministic bag-of-words embedder for tests and the keyless eval run: no model, no
    download. Its model name differs, so the gateway never compares its vectors with real ones."""

    model_name = "hash-bow-384"

    def _embed(self, text: str) -> list[float]:
        vector = [0.0] * EMBEDDING_DIM
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            if len(word) > 2:
                word = word.rstrip("s") or word
                vector[
                    int(hashlib.md5(word.encode(), usedforsecurity=False).hexdigest(), 16)
                    % EMBEDDING_DIM
                ] += 1.0
        norm = sum(v * v for v in vector) ** 0.5 or 1.0
        return [v / norm for v in vector]

    def embed_query(self, text: str) -> list[float]:
        return self._embed(text)

    def embed_passages(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._embed(t) for t in texts]


@cache
def local_embedder() -> LocalEmbedder:
    return LocalEmbedder()


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def rank(query: Sequence[float], chunks: Sequence[tuple[Chunk, Sequence[float]]]) -> list[Chunk]:
    """In-memory ranking (the labeled eval); pgvector's `<=>` does the same in the gateway."""
    return [c for c, _ in sorted(chunks, key=lambda cv: -cosine(query, cv[1]))]


@dataclass(frozen=True)
class Labeled:
    question: str
    expected: str  # `<doc_id>#<slug>`


def load_labeled(path: Path) -> list[Labeled]:
    raw: list[dict[str, Any]] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [Labeled(str(r["question"]), str(r["expected"])) for r in raw]


# -- indexing into pgvector ------------------------------------------------------------------


@dataclass
class IndexReport:
    indexed: list[str] = field(default_factory=list)  # "<customer>/<doc>@v<n>"
    unchanged: list[str] = field(default_factory=list)
    retired: list[str] = field(default_factory=list)


def _vector(values: Sequence[float]) -> str:
    return "[" + ",".join(f"{v:.7g}" for v in values) + "]"


def index_docs(
    dsn: str, customer_id: str, docs: Sequence[KnowledgeDoc], embedder: Embedder
) -> IndexReport:
    """Bring one customer's indexed docs in line with its config, in one transaction.

    - A new (doc_id, version) is embedded and becomes the active version; the old one stays,
      inactive, so a past call's citation still resolves.
    - The same (doc_id, version) with different content is refused: bump the version.
    - A version lower than the active one is refused. A doc no longer listed is retired.
    - Chunks embedded by another model are re-embedded.
    """
    import psycopg

    report = IndexReport()
    with psycopg.connect(dsn) as conn, conn.transaction():
        for doc in docs:
            name = f"{customer_id}/{doc.doc_id}@v{doc.version}"
            row = conn.execute(
                "select content_sha256, (select embedding_model from knowledge_chunks c"
                "  where c.customer_id = d.customer_id and c.doc_id = d.doc_id"
                "  and c.doc_version = d.version limit 1)"
                " from knowledge_docs d where customer_id = %s and doc_id = %s and version = %s",
                (customer_id, doc.doc_id, doc.version),
            ).fetchone()
            if row and row[0] != doc.sha256:
                raise KnowledgeDocError(
                    f"{name}: content changed but version didn't; bump `version` in its front matter"
                )
            active = conn.execute(
                "select max(version) from knowledge_docs"
                " where customer_id = %s and doc_id = %s and active",
                (customer_id, doc.doc_id),
            ).fetchone()
            if active and active[0] is not None and active[0] > doc.version:
                raise KnowledgeDocError(f"{name}: version {active[0]} is already active")
            if row and row[1] == embedder.model_name:
                conn.execute(
                    "update knowledge_docs set active = (version = %s)"
                    " where customer_id = %s and doc_id = %s",
                    (doc.version, customer_id, doc.doc_id),
                )
                report.unchanged.append(name)
                continue
            vectors = embedder.embed_passages([c.embedding_text() for c in doc.chunks])
            conn.execute(
                "update knowledge_docs set active = false where customer_id = %s and doc_id = %s",
                (customer_id, doc.doc_id),
            )
            conn.execute(
                "insert into knowledge_docs (customer_id, doc_id, version, title, effective,"
                " content_sha256, source_path, active) values (%s, %s, %s, %s, %s, %s, %s, true)"
                " on conflict (customer_id, doc_id, version) do update set active = true",
                (customer_id, doc.doc_id, doc.version, doc.title, doc.effective, doc.sha256,
                 doc.source_path),
            )  # fmt: skip
            conn.execute(
                "delete from knowledge_chunks where customer_id = %s and doc_id = %s"
                " and doc_version = %s",
                (customer_id, doc.doc_id, doc.version),
            )
            with conn.cursor() as cur:
                cur.executemany(
                    "insert into knowledge_chunks (chunk_id, customer_id, doc_id, doc_version,"
                    " section, ordinal, text, embedding_model, embedding)"
                    " values (%s, %s, %s, %s, %s, %s, %s, %s, %s::vector)",
                    [
                        (c.chunk_id, customer_id, c.doc_id, c.doc_version, c.section, c.ordinal,
                         c.text, embedder.model_name, _vector(v))
                        for c, v in zip(doc.chunks, vectors, strict=True)
                    ],
                )  # fmt: skip
            report.indexed.append(name)
        listed = [d.doc_id for d in docs]
        retired = conn.execute(
            "update knowledge_docs set active = false where customer_id = %s and active"
            " and not (doc_id = any(%s)) returning doc_id, version",
            (customer_id, listed),
        ).fetchall()
        report.retired += [f"{customer_id}/{d}@v{v}" for d, v in retired]
    return report


def labeled_accuracy(
    docs: Sequence[KnowledgeDoc], labeled: Sequence[Labeled], embedder: Embedder
) -> tuple[float, float, list[tuple[str, str, str]]]:
    """(top-1, top-3, misses) for a labeled set, ranked in memory like the gateway ranks."""
    chunks = [c for d in docs for c in d.chunks]
    vectors = embedder.embed_passages([c.embedding_text() for c in chunks])
    pairs = list(zip(chunks, vectors, strict=True))
    top1 = top3 = 0
    misses = []
    for item in labeled:
        ranked = [c.label for c in rank(embedder.embed_query(item.question), pairs)]
        top1 += ranked[0] == item.expected
        top3 += item.expected in ranked[:3]
        if ranked[0] != item.expected:
            misses.append((item.question, item.expected, ranked[0]))
    n = len(labeled) or 1
    return top1 / n, top3 / n, misses


def main(argv: Sequence[str] | None = None) -> None:
    import argparse
    import os
    import sys

    from voice_runtime.config import load_deployment

    parser = argparse.ArgumentParser(prog="python -m voice_runtime.knowledge")
    parser.add_argument("command", choices=["index", "eval"])
    parser.add_argument("deployments", nargs="+", type=Path)
    args = parser.parse_args(argv)
    embedder = local_embedder()
    for path in args.deployments:
        d = load_deployment(path)
        k = d.knowledge
        if not k or not k.docs:
            print(f"{d.customer.id}: no knowledge docs")
            continue
        docs = load_docs(path, d.customer.id, k.docs)
        if args.command == "index":
            dsn = os.environ.get("DATABASE_URL")
            if not dsn:
                sys.exit("DATABASE_URL is not set")
            r = index_docs(dsn, d.customer.id, docs, embedder)
            chunks = sum(len(doc.chunks) for doc in docs)
            print(f"{d.customer.id}: {len(r.indexed)} indexed, {len(r.unchanged)} unchanged, "
                  f"{len(r.retired)} retired ({chunks} chunks)")  # fmt: skip
        elif k.labeled_set:
            top1, top3, misses = labeled_accuracy(docs, load_labeled(Path(k.labeled_set)), embedder)
            print(f"{d.customer.id}: top-1 {top1:.0%}, top-3 {top3:.0%}")
            for question, expected, got in misses:
                print(f"  miss: {question!r} -> {got} (expected {expected})")


if __name__ == "__main__":
    main()
