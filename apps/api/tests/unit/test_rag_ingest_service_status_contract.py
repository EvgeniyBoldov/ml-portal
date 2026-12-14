from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.schemas.common import DocumentStatus
from app.schemas.rag import IngestProgress, IngestRequest
from app.services.rag_ingest_service import RAGIngestService


def _service() -> tuple[RAGIngestService, MagicMock]:
    session = MagicMock(execute=AsyncMock())
    factory = MagicMock(tenant_id=uuid4())
    status_manager = MagicMock()
    service = RAGIngestService(session, factory, status_manager)
    service.rag_repo = MagicMock()
    return service, status_manager


@pytest.mark.asyncio
async def test_start_ingest_uses_graph_policy_not_document_status() -> None:
    """A queued graph must not depend on a missing document enum member."""
    service, status_manager = _service()
    document_id = uuid4()
    service.rag_repo.get_by_id = AsyncMock(return_value=SimpleNamespace(status="uploaded"))
    status_manager.get_ingest_policy = AsyncMock(return_value={"start_allowed": True})
    status_manager._get_target_models = AsyncMock(return_value=["default"])
    status_manager.start_ingest = AsyncMock()
    service._runs.create = AsyncMock(return_value=SimpleNamespace(id=uuid4()))
    service._commit_and_dispatch = AsyncMock(return_value="outbox-id")
    service._get_progress = AsyncMock(return_value=IngestProgress(
        document_id=document_id,
        current_step="extract",
        progress=0,
    ))

    response = await service.start_ingest(IngestRequest(document_id=document_id))

    assert response.status is DocumentStatus.PROCESSING
    status_manager.start_ingest.assert_awaited_once_with(document_id)


@pytest.mark.asyncio
async def test_start_ingest_returns_existing_graph_run_without_creating_another() -> None:
    service, status_manager = _service()
    document_id = uuid4()
    service.rag_repo.get_by_id = AsyncMock(return_value=SimpleNamespace(status="uploaded"))
    status_manager.get_ingest_policy = AsyncMock(return_value={
        "start_allowed": False,
        "start_reason": "ingest_already_running",
    })
    status_manager.start_ingest = AsyncMock()
    service._get_progress = AsyncMock(return_value=IngestProgress(
        document_id=document_id,
        current_step="extract",
        progress=10,
    ))

    response = await service.start_ingest(IngestRequest(document_id=document_id))

    assert response.status is DocumentStatus.PROCESSING
    status_manager.start_ingest.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_chunks", ["current", "obsolete"])
async def test_retry_index_only_uses_artifact_for_current_chunks(monkeypatch, stored_chunks):
    service, status = _service()
    document_id = uuid4()
    service.source_repo.get_by_id = AsyncMock(return_value=SimpleNamespace(meta={
        "chunks_key": "current", "embedding_artifacts": {
            "model": {"key": "vectors", "chunks_key": stored_chunks, "embedding_fingerprint": "space"},
        },
    }))
    service._runs.create = AsyncMock(return_value=SimpleNamespace(id=uuid4()))
    service._commit_and_dispatch = AsyncMock(return_value="outbox-id")
    service.reindex_document = AsyncMock(return_value={"status": "reindex_started"})
    status.retry_stage = AsyncMock()
    monkeypatch.setattr("app.services.vector_index_service.VectorIndexService.resolve",
                        AsyncMock(return_value=SimpleNamespace(fingerprint="space")))
    monkeypatch.setattr("app.adapters.s3_client.s3_manager.object_exists", AsyncMock(return_value=True))

    assert (await service.retry_index(document_id, "model"))["status"] == "reindex_started"
    if stored_chunks == "current":
        status.retry_stage.assert_awaited_once_with(document_id, "index.model")
        assert service._runs.create.await_args.kwargs["resume_stage"] == "index"
        assert service._runs.create.await_args.kwargs["payload"]["embeddings_key"] == "vectors"
        service.reindex_document.assert_not_awaited()
    else:
        service.reindex_document.assert_awaited_once_with(document_id, "model")
        service._runs.create.assert_not_awaited()
