"""Retry physical cleanup independently of the document deletion request."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select

from app.adapters.impl.qdrant import QdrantVectorStore
from app.adapters.s3_client import s3_manager
from app.celery_app import app as celery_app
from app.core.logging import get_logger
from app.models.rag import RAGDocument
from app.models.rag_ingest import RAGArtifactCleanup
from app.services.rag_artifact_cleanup import enqueue_cleanup_targets
from app.services.vector_index_service import physical_index_prefix
from app.workers.session_factory import get_worker_session

logger = get_logger(__name__)
_MAX_ATTEMPTS = 8


async def _delete_artifacts(command: RAGArtifactCleanup) -> None:
    payload = command.payload
    bucket = payload["bucket"]
    for key in payload["keys"]:
        if not await s3_manager.delete_object(bucket, key):
            raise OSError("S3 object cleanup failed")
    for prefix in payload["prefixes"]:
        if not await s3_manager.delete_folder(bucket, prefix):
            raise OSError("S3 prefix cleanup failed")

    store = QdrantVectorStore()
    client = await store.get_client()
    try:
        names = await store.collection_names()
        bases = set(payload["vector_bases"])
        prefixes = tuple(
            [physical_index_prefix(base) for base in bases]
            + [f"{base}__" for base in bases]
            + [f"{tenant_id}__" for tenant_id in payload["legacy_tenants"]]
        )
        for name in sorted(names):
            if name in bases or name.startswith(prefixes):
                await store.delete_by_filter(name, {"source_id": str(command.document_id)})
    finally:
        await client.close()


async def _process_cleanup() -> bool:
    async with get_worker_session() as session:
        command = await session.scalar(
            select(RAGArtifactCleanup)
            .where(
                RAGArtifactCleanup.status == "pending",
                RAGArtifactCleanup.available_at <= datetime.now(timezone.utc),
            )
            .order_by(RAGArtifactCleanup.available_at, RAGArtifactCleanup.document_id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if command is None:
            return False

        if await session.get(RAGDocument, command.document_id) is not None:
            command.status = "cancelled"
            command.last_error = "Document still exists"
        else:
            command.attempts += 1
            try:
                await _delete_artifacts(command)
            except Exception as exc:
                logger.warning("RAG artifact cleanup failed document=%s", command.document_id, exc_info=True)
                command.last_error = str(exc)[:1000]
                if command.attempts >= _MAX_ATTEMPTS:
                    command.status = "failed"
                else:
                    delay = min(3600, 30 * 2 ** (command.attempts - 1))
                    command.available_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
            else:
                command.status = "completed"
                command.last_error = None
        await session.commit()
        return True


@celery_app.task(queue="cleanup_low", acks_late=True, reject_on_worker_lost=True)
def reconcile_rag_artifact_cleanup() -> int:
    async def run_batch() -> int:
        count = 0
        deadline = asyncio.get_running_loop().time() + 45
        while count < 25 and asyncio.get_running_loop().time() < deadline and await _process_cleanup():
            count += 1
        return count

    return asyncio.run(run_batch())


@celery_app.task(queue="cleanup_low", bind=True, max_retries=3)
def cleanup_document_artifacts(self, tenant_id: str, source_id: str) -> None:
    """Accept cleanup messages enqueued by older versions of Portal."""
    async def enqueue() -> None:
        async with get_worker_session() as session:
            document_id = UUID(source_id)
            if await session.get(RAGDocument, document_id) is None:
                await enqueue_cleanup_targets(session, document_id, UUID(tenant_id))
                await session.commit()

    try:
        asyncio.run(enqueue())
    except Exception as exc:
        raise self.retry(exc=exc, countdown=60)
