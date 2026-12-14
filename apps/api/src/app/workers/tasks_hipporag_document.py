"""Native HippoRAG indexing after the existing document RAG pipeline."""
from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

from celery import Task
from sqlalchemy import update, text

from app.celery_app import app as celery_app
from app.core.logging import get_logger
from app.models.rag_ingest import RAGIngestStageOutbox
from app.repositories.long_memory_config_repository import LongMemoryConfigRepository
from app.services.hipporag_service import HippoRAGService
from app.workers.session_factory import get_worker_session

logger = get_logger(__name__)


@celery_app.task(queue="memory", bind=True, acks_late=True, reject_on_worker_lost=True,
                autoretry_for=(Exception,), retry_backoff=True, retry_kwargs={"max_retries": 3})
def index_hipporag_document(self: Task, index_results: Any, tenant_id: str,
                           manual_request_id: str | None = None,
                           ingest_run_id: str | None = None) -> dict[str, Any]:
    # Compatibility for previously persisted post-index outbox commands.
    rows = index_results if isinstance(index_results, list) else [index_results]
    source_id = next((str(row["source_id"]) for row in rows if isinstance(row, dict) and row.get("source_id")), "")
    if not source_id:
        raise ValueError("HippoRAG indexing requires a source_id")
    async def enqueue() -> str | None:
        from app.services.long_memory_document_service import LongMemoryDocumentService
        async with get_worker_session() as session:
            operation = await LongMemoryDocumentService(session).enqueue(UUID(source_id), "add", automatic=True,
                ingest_run_id=ingest_run_id)
            if ingest_run_id:
                await session.execute(update(RAGIngestStageOutbox).where(
                    RAGIngestStageOutbox.run_id == UUID(ingest_run_id),
                    RAGIngestStageOutbox.stage_key.in_(("hipporag", "shadow")),
                ).values(status="completed"))
            await session.commit()
            return str(operation.id) if operation else None
    operation_id = asyncio.run(enqueue())
    if operation_id:
        from app.workers.tasks_long_memory_documents import execute_long_memory_document
        execute_long_memory_document.delay(operation_id)
    return {"source_id": source_id, "operation_id": operation_id, "status": "queued" if operation_id else "disabled"}


@celery_app.task(queue="memory", acks_late=True, reject_on_worker_lost=True)
def reconcile_long_memory_reindex() -> dict[str, Any]:
    """Consume committed selection requests; crashes leave requests retryable."""
    async def execute() -> dict[str, Any]:
        async with get_worker_session() as session:
            if not await session.scalar(text("SELECT pg_try_advisory_xact_lock(hashtext('long-memory-encoder-rebuild'))")):
                return {"status": "busy"}
            row = (await session.execute(text("""SELECT id, model_id, created_at FROM long_memory_reindex_requests
                WHERE id = (SELECT id FROM long_memory_reindex_requests ORDER BY created_at DESC, id DESC LIMIT 1)
                    AND status IN ('pending', 'failed') AND attempts < 3 FOR UPDATE"""))).mappings().first()
            if row is None:
                return {"status": "idle"}
            try:
                result = await HippoRAGService(session).reindex_embeddings(model_id=row["model_id"])
            except Exception as exc:
                status, error = "failed", str(exc)[:2000]
                logger.exception("LongMemory reindex failed model_id=%s", row["model_id"])
            else:
                await LongMemoryConfigRepository(session).select_encoder(row["model_id"])
                status, error = "completed", None
                logger.info("LongMemory embeddings rebuilt model_id=%s result=%s", row["model_id"], result)
            await session.execute(text("""UPDATE long_memory_reindex_requests SET status='superseded', updated_at=now()
                WHERE (created_at, id) < (:created_at, :id) AND status IN ('pending', 'failed')"""),
                {"id": row["id"], "created_at": row["created_at"]})
            await session.execute(text("""UPDATE long_memory_reindex_requests SET status=:status,
                attempts=attempts+1, error=:error, updated_at=now() WHERE id=:id"""),
                {"status": status, "error": error, "id": row["id"]})
            await session.commit()
            return {"status": status, "request_id": str(row["id"])}
    return asyncio.run(execute())
