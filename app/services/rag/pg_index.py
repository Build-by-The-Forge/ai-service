"""The durable hybrid-retrieval index on Postgres (P3-4): document_chunks.

One table serves both sides of hybrid retrieval: the pgvector embedding
(dense) and the generated full-text vector (sparse), so a chunk's dense and
sparse entries are written, replaced and deleted together.

- Writes go through replace_asset only: an asset's previous chunks are
  deleted and the new ones inserted in one transaction, so re-indexing
  replaces, an identical re-run is idempotent, and a failure leaves the
  previous index untouched (never a partial one).
- Writes are fenced (P3-6 §7.5): ingestion_fences holds the one
  (run, attempt) allowed to write each asset, raised at dispatch and never
  lowered. replace_asset locks that row and writes only if its attempt
  equals it, so a superseded or late attempt changes nothing
  (STALE_INDEX_WRITE), even when the index holds no newer rows.
- Every read and delete filters on the verified tenant inside the SQL;
  nothing is read across tenants and filtered afterwards.
- Every read joins each chunk to its document's scope (M3-D, asset_scopes)
  and returns only RETRIEVABLE_SCOPES, inside the SQL and before any
  ranking or limit. A document without a scope row is `unknown` and never
  returned; its chunks carry no copy of the scope that could go stale.
  The filter's denied_assets are excluded the same way, whatever their
  stored scope.
- Dense queries use the HNSW index with pgvector 0.8's iterative scan, so a
  tenant filter cannot starve the result set; sparse queries OR the query's
  terms (plainto_tsquery would AND them and miss most questions) and rank
  with ts_rank_cd, normalized to [0, 1).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from sqlalchemy import Float, and_, delete, func, select, text, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rag.contracts import AllowList, ChunkProvenance, DocumentChunk, RetrievalFilter
from app.core.rag.scope import RETRIEVABLE_SCOPES, KnowledgeScope
from app.core.rag.errors import (
    StaleIndexWriteError,
    TenantContextMissingError,
    VectorStoreError,
)
from app.db.models.asset_scope import AssetScope
from app.db.models.document_chunk import DocumentChunk as ChunkRow
from app.db.models.ingestion_fence import IngestionFence
from app.services.rag.index_fence import RETIRED
from app.services.rag.lexical import LexicalIndexPort
from app.services.rag.scopes import refuse_if_held_elsewhere
from app.services.rag.vector_store import VectorStorePort

if TYPE_CHECKING:
    from app.services.ingestion.chunking import Chunk

STORE = "pgvector"
_COLUMNS = (
    ChunkRow.chunk_id,
    ChunkRow.tenant_id,
    ChunkRow.asset_id,
    ChunkRow.run_number,
    ChunkRow.attempt,
    ChunkRow.chunk_index,
    ChunkRow.page_start,
    ChunkRow.page_end,
    ChunkRow.content,
)
_SPARSE = text(
    "SELECT c.chunk_id, c.tenant_id, c.asset_id, c.run_number, c.attempt, c.chunk_index,"
    " c.page_start, c.page_end, c.content, ts_rank_cd(c.content_tsv, q.query, 32) AS score"
    " FROM document_chunks c"
    " JOIN asset_scopes s ON s.tenant_id = c.tenant_id AND s.asset_id = c.asset_id,"
    " (SELECT replace(plainto_tsquery('english', :query)::text, '&', '|')::tsquery AS query) q"
    " WHERE c.tenant_id = :tenant_id AND c.content_tsv @@ q.query"
    " AND s.scope = ANY(CAST(:scopes AS text[]))"
    " AND NOT (c.asset_id = ANY(CAST(:denied AS text[])))"
    " AND (CAST(:allowed_assets AS text[]) IS NULL OR (c.asset_id, c.run_number, c.attempt) IN"
    " (SELECT * FROM unnest(CAST(:allowed_assets AS text[]), CAST(:allowed_runs AS integer[]),"
    " CAST(:allowed_attempts AS integer[]))))"
    " AND (CAST(:asset_ids AS text[]) IS NULL OR c.asset_id = ANY(CAST(:asset_ids AS text[])))"
    " ORDER BY score DESC, c.chunk_id LIMIT :top_k"
)

_ALLOWED_VERSION = text(
    "(document_chunks.asset_id, document_chunks.run_number, document_chunks.attempt) IN"
    " (SELECT * FROM unnest(CAST(:allowed_assets AS text[]), CAST(:allowed_runs AS integer[]),"
    " CAST(:allowed_attempts AS integer[])))"
)


def _tenant(tenant_id: str | None) -> str:
    if not tenant_id or not tenant_id.strip():
        raise TenantContextMissingError("the chunk index requires the verified tenant_id")
    return tenant_id


def _scopes(filter: RetrievalFilter) -> list[str]:
    """A personal document is returned only under an allow-list, which holds
    it for its owner alone; without one, only institutional documents are."""
    if filter.allowed is None:
        return list(RETRIEVABLE_SCOPES)
    return [*RETRIEVABLE_SCOPES, KnowledgeScope.PERSONAL.value]


def _allowed_arrays(allowed: AllowList) -> dict[str, list[Any] | None]:
    """The allow-list as three parallel arrays, or NULLs when there is none."""
    if allowed is None:
        return {"allowed_assets": None, "allowed_runs": None, "allowed_attempts": None}
    versions = sorted(allowed)
    return {
        "allowed_assets": [asset_id for asset_id, _, _ in versions],
        "allowed_runs": [run for _, run, _ in versions],
        "allowed_attempts": [attempt for _, _, attempt in versions],
    }


def _to_contract(row: Any) -> DocumentChunk:
    return DocumentChunk(
        chunk_id=row.chunk_id,
        tenant_id=row.tenant_id,
        document_id=row.asset_id,
        document_title=row.asset_id,
        content=row.content,
        metadata={
            "run_number": row.run_number,
            "attempt": row.attempt,
            "chunk_index": row.chunk_index,
            "page_start": row.page_start,
            "page_end": row.page_end,
        },
        provenance=ChunkProvenance(source_uri=f"asset:{row.asset_id}", page_number=row.page_start),
    )


class PgChunkIndex(VectorStorePort, LexicalIndexPort):
    store_type = STORE

    def __init__(
        self,
        session_factory: Callable[[], AsyncSession] | None = None,
        *,
        ef_search: int = 100,
    ) -> None:
        self._session_factory = session_factory
        self._ef_search = int(ef_search)

    def _session(self) -> AsyncSession:
        if self._session_factory is None:
            from app.db.session import get_async_session_local

            self._session_factory = get_async_session_local()
        return self._session_factory()

    async def raise_fence(
        self, *, tenant_id: str, asset_id: str, run_number: int, attempt: int
    ) -> tuple[int, int]:
        """Raise the asset's fence to (run_number, attempt) unless it is
        already that or higher; returns the fence now in force.

        An asset another tenant already owns (its fence or its scope) is
        refused with AssetHeldByAnotherTenantError and nothing is written. The
        check and the write share one transaction under the asset's advisory
        lock, so two tenants naming a new asset at once can't both take it."""
        tenant_id = _tenant(tenant_id)
        insert = pg_insert(IngestionFence).values(
            tenant_id=tenant_id, asset_id=asset_id, run_number=run_number, attempt=attempt
        )
        stmt = insert.on_conflict_do_update(
            index_elements=[IngestionFence.tenant_id, IngestionFence.asset_id],
            set_={
                "run_number": insert.excluded.run_number,
                "attempt": insert.excluded.attempt,
                "updated_at": func.now(),
            },
            where=tuple_(insert.excluded.run_number, insert.excluded.attempt)
            > tuple_(IngestionFence.run_number, IngestionFence.attempt),
        )
        try:
            async with self._session() as db, db.begin():
                await refuse_if_held_elsewhere(
                    db, tenant_id=tenant_id, asset_id=asset_id, lock=True
                )
                await db.execute(stmt)
                row = (
                    await db.execute(
                        select(IngestionFence.run_number, IngestionFence.attempt).where(
                            IngestionFence.tenant_id == tenant_id,
                            IngestionFence.asset_id == asset_id,
                        )
                    )
                ).one()
        except SQLAlchemyError as exc:
            raise VectorStoreError(f"{type(exc).__name__}: {exc}", store_type=STORE) from exc
        return int(row.run_number), int(row.attempt)

    async def retire_asset(self, *, tenant_id: str, asset_id: str) -> int:
        """Delete the asset's chunks and raise its fence to RETIRED in one
        transaction. A write in progress holds the fence row's lock, so this
        waits for it and then removes what it wrote; any later write finds a
        fence it can't equal. Another tenant's asset is refused."""
        tenant_id = _tenant(tenant_id)
        insert = pg_insert(IngestionFence).values(
            tenant_id=tenant_id, asset_id=asset_id, run_number=RETIRED[0], attempt=RETIRED[1]
        )
        stmt = insert.on_conflict_do_update(
            index_elements=[IngestionFence.tenant_id, IngestionFence.asset_id],
            set_={
                "run_number": insert.excluded.run_number,
                "attempt": insert.excluded.attempt,
                "updated_at": func.now(),
            },
        )
        try:
            async with self._session() as db, db.begin():
                await refuse_if_held_elsewhere(
                    db, tenant_id=tenant_id, asset_id=asset_id, lock=True
                )
                await db.execute(stmt)
                result = await db.execute(
                    delete(ChunkRow).where(
                        ChunkRow.tenant_id == tenant_id, ChunkRow.asset_id == asset_id
                    )
                )
        except SQLAlchemyError as exc:
            raise VectorStoreError(f"{type(exc).__name__}: {exc}", store_type=STORE) from exc
        return int(getattr(result, "rowcount", 0) or 0)

    async def replace_asset(
        self,
        *,
        tenant_id: str,
        asset_id: str,
        run_number: int,
        attempt: int,
        chunks: Sequence[Chunk],
        embeddings: Sequence[Sequence[float]],
        embedding_model: str,
    ) -> int:
        tenant_id = _tenant(tenant_id)
        if len(chunks) != len(embeddings):
            raise ValueError(f"{len(chunks)} chunks but {len(embeddings)} embeddings")
        rows = [
            ChunkRow(
                chunk_id=chunk.chunk_id,
                tenant_id=tenant_id,
                asset_id=asset_id,
                run_number=run_number,
                attempt=attempt,
                chunk_index=chunk.index,
                page_start=chunk.page_start,
                page_end=chunk.page_end,
                content=chunk.text,
                embedding=list(vector),
                embedding_model=embedding_model,
            )
            for chunk, vector in zip(chunks, embeddings)
        ]
        try:
            async with self._session() as db, db.begin():
                # The fence row's lock also serialises concurrent writers.
                fence = (
                    await db.execute(
                        select(IngestionFence.run_number, IngestionFence.attempt)
                        .where(
                            IngestionFence.tenant_id == tenant_id,
                            IngestionFence.asset_id == asset_id,
                        )
                        .with_for_update()
                    )
                ).first()
                if fence is None or (fence.run_number, fence.attempt) != (run_number, attempt):
                    raise StaleIndexWriteError(
                        f"attempt ({run_number}, {attempt}) is not the asset's fence "
                        f"{tuple(fence) if fence else None}; nothing was written"
                    )
                await db.execute(
                    delete(ChunkRow).where(
                        ChunkRow.tenant_id == tenant_id, ChunkRow.asset_id == asset_id
                    )
                )
                db.add_all(rows)
        except SQLAlchemyError as exc:
            raise VectorStoreError(f"{type(exc).__name__}: {exc}", store_type=STORE) from exc
        return len(rows)

    async def query_dense(
        self, vector: list[float], filter: RetrievalFilter, top_k: int = 10
    ) -> list[tuple[DocumentChunk, float]]:
        tenant_id = _tenant(filter.tenant_id)
        if filter.allowed is not None and not filter.allowed:
            return []
        distance = ChunkRow.embedding.op("<=>", return_type=Float)(vector)
        stmt = (
            select(*_COLUMNS, distance.label("distance"))
            .join(
                AssetScope,
                and_(
                    AssetScope.tenant_id == ChunkRow.tenant_id,
                    AssetScope.asset_id == ChunkRow.asset_id,
                ),
            )
            .where(ChunkRow.tenant_id == tenant_id, AssetScope.scope.in_(_scopes(filter)))
            .order_by(distance)
            .limit(top_k)
        )
        if filter.document_ids:
            stmt = stmt.where(ChunkRow.asset_id.in_(filter.document_ids))
        if filter.denied_assets:
            stmt = stmt.where(ChunkRow.asset_id.not_in(sorted(filter.denied_assets)))
        if filter.allowed is not None:
            stmt = stmt.where(_ALLOWED_VERSION.bindparams(**_allowed_arrays(filter.allowed)))
        try:
            async with self._session() as db, db.begin():
                await db.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
                await db.execute(text(f"SET LOCAL hnsw.ef_search = {self._ef_search}"))
                rows = (await db.execute(stmt)).all()
        except SQLAlchemyError as exc:
            raise VectorStoreError(f"{type(exc).__name__}: {exc}", store_type=STORE) from exc
        # relaxed_order may return near-ties slightly out of order.
        scored = [(_to_contract(r), max(0.0, 1.0 - float(r.distance) / 2.0)) for r in rows]
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return [(c, s) for c, s in scored if s >= filter.min_score]

    async def query_sparse(
        self, query: str, filter: RetrievalFilter, top_k: int = 10
    ) -> list[tuple[DocumentChunk, float]]:
        tenant_id = _tenant(filter.tenant_id)
        if not query.strip() or (filter.allowed is not None and not filter.allowed):
            return []
        params = {
            "query": query,
            "tenant_id": tenant_id,
            "scopes": _scopes(filter),
            **_allowed_arrays(filter.allowed),
            "denied": sorted(filter.denied_assets),
            "asset_ids": list(filter.document_ids) if filter.document_ids else None,
            "top_k": top_k,
        }
        try:
            async with self._session() as db:
                rows = (await db.execute(_SPARSE, params)).all()
        except SQLAlchemyError as exc:
            raise VectorStoreError(f"{type(exc).__name__}: {exc}", store_type=STORE) from exc
        return [(_to_contract(r), float(r.score)) for r in rows if r.score >= filter.min_score]

    async def delete_document(self, tenant_id: str, document_id: str) -> int:
        tenant_id = _tenant(tenant_id)
        try:
            async with self._session() as db, db.begin():
                result = await db.execute(
                    delete(ChunkRow).where(
                        ChunkRow.tenant_id == tenant_id, ChunkRow.asset_id == document_id
                    )
                )
        except SQLAlchemyError as exc:
            raise VectorStoreError(f"{type(exc).__name__}: {exc}", store_type=STORE) from exc
        return int(getattr(result, "rowcount", 0) or 0)

    async def count(self, tenant_id: str) -> int:
        tenant_id = _tenant(tenant_id)
        async with self._session() as db:
            stmt = select(func.count()).select_from(ChunkRow).where(ChunkRow.tenant_id == tenant_id)
            return int((await db.execute(stmt)).scalar_one())

    async def add_chunks(self, chunks: list[DocumentChunk]) -> int:
        raise VectorStoreError(
            "the durable index is written only through replace_asset (whole asset, one "
            "transaction)",
            store_type=STORE,
        )

    async def index_chunks(self, chunks: list[DocumentChunk]) -> int:
        return await self.add_chunks(chunks)
