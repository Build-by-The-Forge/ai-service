"""M4 phase 0: what an allow-list of (asset, run, attempt) costs in retrieval.

    python scripts/measure_allow_list.py [--out report.json]

Needs PostgreSQL with pgvector migrated to head (DATABASE_URL) and the local
embedding model (EMBEDDING_MODEL_DIR). It writes an evaluation tenant and
removes it afterwards; never run it against a database that holds real data.

The index holds the versioned evaluation set, plus two kinds of filler in the
same tenant, all scoped institutional:

- ineligible: near-duplicates of the evaluation chunks (same text, vector
  slightly perturbed), never in the allow-list. They compete for every
  question, so a filtered approximate search that gives up early would return
  too little;
- eligible padding: unrelated text and random vectors, added to the
  allow-list to bring it to the size being measured.

So with the filter, recall@5 should equal the evaluation set indexed alone
(the reference), whatever the list's size. Without it, today's behaviour, the
near-duplicates are retrieved. Latency is one hybrid retrieval (dense and
keyword together), embedding excluded.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import statistics
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import numpy as np
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.rag.pg_index import PgChunkIndex, _to_contract  # noqa: E402

SIZES = (100, 1000, 5000, 10000)
INELIGIBLE_ASSETS = 15000
CHUNKS_PER_FILLER_ASSET = 2
NOISE = 0.025  # per dimension; cosine to the copied vector is about 0.9
REPEATS = 3
TOP_K = 10
BATCH = 1000

_COLUMNS = (
    "c.chunk_id, c.tenant_id, c.asset_id, c.run_number, c.attempt, c.chunk_index,"
    " c.page_start, c.page_end, c.content"
)
_UNNEST = "unnest(CAST(:a AS text[]), CAST(:r AS integer[]), CAST(:t AS integer[]))"
# The membership test, as (join added to FROM, condition added to WHERE).
SHAPES: dict[str, tuple[str, str]] = {
    "none": ("", ""),
    "in_unnest": ("", f" AND (c.asset_id, c.run_number, c.attempt) IN (SELECT * FROM {_UNNEST})"),
    "join_unnest": (
        f" JOIN {_UNNEST} AS al(asset_id, run_number, attempt) ON al.asset_id = c.asset_id"
        " AND al.run_number = c.run_number AND al.attempt = c.attempt",
        "",
    ),
    "any_then_triple": (
        "",
        " AND c.asset_id = ANY(CAST(:a AS text[]))"
        f" AND (c.asset_id, c.run_number, c.attempt) IN (SELECT * FROM {_UNNEST})",
    ),
}


def _script(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _dense_sql(shape: str) -> str:
    join, where = SHAPES[shape]
    return (
        f"SELECT {_COLUMNS}, c.embedding <=> CAST(CAST(:v AS text) AS vector) AS distance"
        " FROM document_chunks c"
        " JOIN asset_scopes s ON s.tenant_id = c.tenant_id AND s.asset_id = c.asset_id"
        f"{join} WHERE c.tenant_id = :tenant_id AND s.scope = 'institutional'{where}"
        " ORDER BY distance LIMIT :top_k"
    )


def _sparse_sql(shape: str) -> str:
    join, where = SHAPES[shape]
    return (
        f"SELECT {_COLUMNS}, ts_rank_cd(c.content_tsv, q.query, 32) AS score"
        " FROM document_chunks c"
        " JOIN asset_scopes s ON s.tenant_id = c.tenant_id AND s.asset_id = c.asset_id"
        f"{join},"
        " (SELECT replace(plainto_tsquery('english', :query)::text, '&', '|')::tsquery"
        " AS query) q"
        " WHERE c.tenant_id = :tenant_id AND c.content_tsv @@ q.query"
        f" AND s.scope = 'institutional'{where}"
        " ORDER BY score DESC, c.chunk_id LIMIT :top_k"
    )


def _literal(vector: Any) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in vector) + "]"


class Measured(PgChunkIndex):
    """The production index with one membership shape added to both queries."""

    def __init__(self, sessions: Any, shape: str, allowed: list[tuple[str, int, int]]) -> None:
        super().__init__(sessions)
        self.shape = shape
        self.dense_rows: list[int] = []
        self._allowed: dict[str, Any] = {}
        if shape != "none":
            self._allowed = {
                "a": [a for a, _, _ in allowed],
                "r": [r for _, r, _ in allowed],
                "t": [t for _, _, t in allowed],
            }

    async def _dense(
        self, db: Any, vector: Any, tenant_id: str, top_k: int, prefix: str = ""
    ) -> Any:
        await db.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
        await db.execute(text(f"SET LOCAL hnsw.ef_search = {self._ef_search}"))
        params = {"v": _literal(vector), "tenant_id": tenant_id, "top_k": top_k, **self._allowed}
        return (await db.execute(text(prefix + _dense_sql(self.shape)), params)).all()

    async def query_dense(self, vector, filter, top_k=10):  # type: ignore[no-untyped-def]
        async with self._session() as db, db.begin():
            rows = await self._dense(db, vector, filter.tenant_id, top_k)
        self.dense_rows.append(len(rows))
        scored = [(_to_contract(r), max(0.0, 1.0 - float(r.distance) / 2.0)) for r in rows]
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored

    async def query_sparse(self, query, filter, top_k=10):  # type: ignore[no-untyped-def]
        params = {"query": query, "tenant_id": filter.tenant_id, "top_k": top_k, **self._allowed}
        async with self._session() as db:
            rows = (await db.execute(text(_sparse_sql(self.shape)), params)).all()
        return [(_to_contract(r), float(r.score)) for r in rows]

    async def plan(self, vector: Any, tenant_id: str) -> dict[str, Any]:
        """The dense query's plan: which indexes it used, and its own time."""
        prefix = "EXPLAIN (ANALYZE, FORMAT JSON) "
        async with self._session() as db, db.begin():
            rows = await self._dense(db, vector, tenant_id, TOP_K * 2, prefix)
        raw = rows[0][0]
        explained = (json.loads(raw) if isinstance(raw, str) else raw)[0]
        indexes: set[str] = set()
        pending = [explained["Plan"]]
        while pending:
            node = pending.pop()
            if "Index Name" in node:
                indexes.add(node["Index Name"])
            pending.extend(node.get("Plans", []))
        return {"indexes": sorted(indexes), "ms": round(explained["Execution Time"], 1)}


async def _insert(sessions: Any, tenant_id: str, assets: list[str], chunks: list[dict]) -> None:
    """Filler written directly: the fence rules are not what is measured."""
    async with sessions() as db, db.begin():
        await db.execute(
            text(
                "INSERT INTO asset_scopes (tenant_id, asset_id, scope, version)"
                " VALUES (:tenant_id, :asset_id, 'institutional', 1)"
            ),
            [{"tenant_id": tenant_id, "asset_id": a} for a in assets],
        )
    statement = text(
        "INSERT INTO document_chunks (chunk_id, tenant_id, asset_id, run_number, attempt,"
        " chunk_index, page_start, page_end, content, embedding, embedding_model)"
        " VALUES (:chunk_id, :tenant_id, :asset_id, 1, 1, :chunk_index, 1, 1, :content,"
        " CAST(CAST(:embedding AS text) AS vector), 'filler')"
    )
    for start in range(0, len(chunks), BATCH):
        async with sessions() as db, db.begin():
            await db.execute(statement, chunks[start : start + BATCH])


def _filler(
    tenant_id: str, prefix: str, count: int, make: Any
) -> tuple[list[str], list[dict[str, Any]]]:
    assets = [f"{prefix}-{i:06d}" for i in range(count)]
    chunks = []
    for i, asset_id in enumerate(assets):
        for c in range(CHUNKS_PER_FILLER_ASSET):
            content, vector = make(i, c)
            chunks.append(
                {
                    "chunk_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{asset_id}/{c}")),
                    "tenant_id": tenant_id,
                    "asset_id": asset_id,
                    "chunk_index": c,
                    "content": content,
                    "embedding": _literal(vector),
                }
            )
    return assets, chunks


def _unit(vector: Any) -> Any:
    return vector / np.linalg.norm(vector)


async def _clear(sessions: Any, tenant_id: str) -> None:
    for table in ("document_chunks", "asset_scopes", "ingestion_fences"):
        async with sessions() as db, db.begin():
            await db.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": tenant_id})


async def _measure(
    evaluate: Any, dataset: Any, index: Measured, embedder: Any, vectors: list[Any]
) -> dict[str, Any]:
    tenant_id = evaluate.EVAL_TENANT
    rankings = await evaluate.rank_all(dataset, index, embedder, tenant_id)
    scores = {s: evaluate.score(dataset.questions, rankings[s]) for s in evaluate.STRATEGIES}
    fewest_dense = min(index.dense_rows)

    class Filter:
        pass

    scope = Filter()
    scope.tenant_id = tenant_id  # type: ignore[attr-defined]
    timings: list[float] = []
    for repeat in range(REPEATS + 1):
        for question, vector in zip(dataset.questions, vectors):
            start = time.perf_counter()
            await asyncio.gather(
                index.query_dense(vector, scope, top_k=TOP_K),
                index.query_sparse(question["question"], scope, top_k=TOP_K),
            )
            if repeat:  # the first pass warms the cache
                timings.append((time.perf_counter() - start) * 1000.0)
    cuts = statistics.quantiles(timings, n=100)
    return {
        "recall@5": {s: scores[s]["recall@5"] for s in evaluate.STRATEGIES},
        "p50_ms": round(statistics.median(timings), 1),
        "p95_ms": round(cuts[94], 1),
        "samples": len(timings),
        "fewest_dense_rows": fewest_dense,
        "plan": await index.plan(vectors[0], tenant_id),
    }


async def run() -> dict[str, Any]:
    from app.db.session import get_async_session_local, reset_engine
    from app.services.rag.onnx_embedder import OnnxMiniLMEmbedder
    from app.services.rag.scopes import PgScopeStore

    evaluate = _script("evaluate_retrieval")
    dataset = evaluate.load_dataset(ROOT / "data" / "retrieval_eval" / "v1")
    sessions = get_async_session_local()
    embedder = OnnxMiniLMEmbedder(os.environ["EMBEDDING_MODEL_DIR"], threads=os.cpu_count() or 1)
    tenant_id = evaluate.EVAL_TENANT
    generator = np.random.default_rng(4)
    report: dict[str, Any] = {"dataset": dataset.sha256, "results": []}
    await _clear(sessions, tenant_id)
    try:
        await evaluate.index_corpus(
            dataset, PgChunkIndex(sessions), embedder, PgScopeStore(sessions), tenant_id
        )
        async with sessions() as db:
            rows = (
                await db.execute(
                    text(
                        "SELECT content, embedding::text AS e FROM document_chunks"
                        " WHERE tenant_id = :t ORDER BY chunk_id"
                    ),
                    {"t": tenant_id},
                )
            ).all()
        originals = [(r.content, np.array(json.loads(r.e), dtype=float)) for r in rows]
        vectors = [await embedder.embed_text(q["question"]) for q in dataset.questions]
        corpus = [(doc_id, 1, 1) for doc_id in sorted(dataset.documents)]
        reference = await _measure(
            evaluate, dataset, Measured(sessions, "none", []), embedder, vectors
        )
        report["reference_corpus_only"] = reference

        def near_duplicate(i: int, c: int) -> tuple[str, Any]:
            content, vector = originals[(i * CHUNKS_PER_FILLER_ASSET + c) % len(originals)]
            return content, _unit(vector + generator.normal(0.0, NOISE, vector.shape))

        def unrelated(i: int, c: int) -> tuple[str, Any]:
            words = " ".join(f"pad{generator.integers(100000)}" for _ in range(40))
            return words, _unit(generator.normal(0.0, 1.0, originals[0][1].shape))

        ineligible, chunks = _filler(tenant_id, "ineligible", INELIGIBLE_ASSETS, near_duplicate)
        await _insert(sessions, tenant_id, ineligible, chunks)
        padding, chunks = _filler(tenant_id, "eligible", max(SIZES) - len(corpus), unrelated)
        await _insert(sessions, tenant_id, padding, chunks)
        async with sessions() as db, db.begin():
            await db.execute(text("ANALYZE document_chunks"))
            await db.execute(text("ANALYZE asset_scopes"))
        async with sessions() as db:
            report["chunks_in_index"] = (
                await db.execute(
                    text("SELECT count(*) FROM document_chunks WHERE tenant_id = :t"),
                    {"t": tenant_id},
                )
            ).scalar_one()

        unfiltered = await _measure(
            evaluate, dataset, Measured(sessions, "none", []), embedder, vectors
        )
        report["results"].append({"shape": "none", "allowed": 0, **unfiltered})
        for size in SIZES:
            allowed = sorted(corpus + [(a, 1, 1) for a in padding[: size - len(corpus)]])
            body = json.dumps(
                [{"asset_id": a, "run_number": r, "attempt": t} for a, r, t in allowed],
                separators=(",", ":"),
            )
            for shape in SHAPES:
                if shape == "none":
                    continue
                result = await _measure(
                    evaluate, dataset, Measured(sessions, shape, allowed), embedder, vectors
                )
                report["results"].append(
                    {"shape": shape, "allowed": size, "payload_bytes": len(body), **result}
                )
                print(json.dumps(report["results"][-1]), flush=True)
    finally:
        await _clear(sessions, tenant_id)
        await reset_engine()
    return report


def markdown(report: dict[str, Any]) -> str:
    rows = [
        f"Chunks in the index: {report['chunks_in_index']}. Reference (evaluation set alone):"
        f" recall@5 {report['reference_corpus_only']['recall@5']}.",
        "",
        "| Membership shape | Allowed | p50 ms | p95 ms | recall@5 hybrid | dense | keyword"
        " | fewest dense rows | dense plan indexes |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in report["results"]:
        recall = r["recall@5"]
        rows.append(
            f"| {r['shape']} | {r['allowed']} | {r['p50_ms']} | {r['p95_ms']} | {recall['hybrid']}"
            f" | {recall['dense']} | {recall['keyword']} | {r['fewest_dense_rows']}"
            f" | {', '.join(r['plan']['indexes'])} |"
        )
    return "\n".join(rows) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    report = asyncio.run(run())
    if args.out:
        args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    table = markdown(report)
    print(table)
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(table)
    return 0


if __name__ == "__main__":
    sys.exit(main())
