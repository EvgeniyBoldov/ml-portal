from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.api.v1.routers.rag import lifecycle
from app.services.long_memory_document_service import LongMemoryDocumentService


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("endpoint", "action"),
    [
        (lifecycle.archive_rag_document, "delete"),
        (lifecycle.unarchive_rag_document, "add"),
        (lifecycle.delete_rag_document, "delete"),
    ],
)
async def test_document_route_persists_long_memory_command_before_dispatch(monkeypatch, endpoint, action):
    document = SimpleNamespace(id=uuid4(), tenant_id=uuid4(), s3_key_processed="canonical.json")
    operation = SimpleNamespace(id=uuid4())
    effects = Mock()
    effects.enqueue = AsyncMock(return_value=operation)
    effects.commit = AsyncMock()
    effects.delete_document = AsyncMock()
    effects.schedule_cleanup = AsyncMock(return_value=None)
    effects.dispatch = Mock()
    session = SimpleNamespace(commit=effects.commit)
    repo_factory = SimpleNamespace(
        get_rag_document_by_id=AsyncMock(return_value=document),
        delete_rag_document=effects.delete_document,
    )
    monkeypatch.setattr(lifecycle, "require_linked_document_content_access", AsyncMock())
    monkeypatch.setattr(lifecycle, "LongMemoryDocumentService", lambda _: SimpleNamespace(enqueue=effects.enqueue))
    monkeypatch.setattr(lifecycle, "_dispatch_long_memory", effects.dispatch)
    monkeypatch.setattr(lifecycle, "get_redis_client", Mock())
    monkeypatch.setattr(lifecycle, "RAGStatusManager", lambda *_: AsyncMock())
    monkeypatch.setattr(lifecycle, "RAGEventPublisher", lambda *_: AsyncMock())
    monkeypatch.setattr("app.runtime.memory.document_retirement.retire_document_memory", AsyncMock(return_value={}))
    monkeypatch.setattr("app.workers.tasks_shadow_document_memory.hipporag_study_rag_document.delay", Mock())
    monkeypatch.setattr(lifecycle, "enqueue_artifact_cleanup", effects.schedule_cleanup)

    await endpoint(str(document.id), session, SimpleNamespace(), repo_factory)

    effects.enqueue.assert_awaited_once_with(document.id, action, automatic=True)
    effects.dispatch.assert_called_once_with(operation)
    order = [call[0] for call in effects.mock_calls]
    assert order.index("enqueue") < order.index("commit") < order.index("dispatch")
    if endpoint is lifecycle.delete_rag_document:
        assert order.index("enqueue") < order.index("schedule_cleanup") < order.index("delete_document") < order.index("commit")


@pytest.mark.asyncio
async def test_automatic_retirement_ignores_current_enablement_and_preserves_policy(monkeypatch):
    document = SimpleNamespace(
        id=uuid4(), tenant_id=uuid4(), status="archived", s3_key_processed="canonical.json",
        long_memory_generation=3,
    )
    session = Mock(flush=AsyncMock())
    service = LongMemoryDocumentService(session)
    service.repository = SimpleNamespace(
        lock_document=AsyncMock(return_value=document),
        enabled=AsyncMock(return_value=False),
        latest=AsyncMock(),
    )
    service.project = AsyncMock()
    policy = Mock()
    monkeypatch.setattr("app.services.long_memory_document_service.DocumentSourceMetadataService", policy)

    operation = await service.enqueue(document.id, "delete", automatic=True)

    assert operation.action == "delete"
    assert operation.generation == 4
    session.add.assert_called_once_with(operation)
    service.repository.enabled.assert_not_awaited()
    policy.assert_not_called()
    assert await service.enqueue(document.id, "add", automatic=True) is None


@pytest.mark.asyncio
async def test_large_normalized_document_fails_long_memory_without_model_request(monkeypatch):
    import json
    from app.models.rag import RAGDocument
    from app.workers import tasks_long_memory_documents as worker

    document_id = uuid4()
    operation = SimpleNamespace(
        id=uuid4(), document_id=document_id, action="add", status="pending",
        generation=1, attempts=0, payload={"canonical_key": "canonical.json"}, progress={},
    )
    document = SimpleNamespace(id=document_id, long_memory_generation=1)
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.scalar.return_value = operation
    session.get.side_effect = lambda model, _: document if model is RAGDocument else operation

    async def project(_, record):
        operation.progress = record
        return False

    hipporag = Mock()
    monkeypatch.setattr(worker, "get_worker_session", lambda: session)
    monkeypatch.setattr(worker, "Redis", SimpleNamespace(from_url=lambda *a, **kw: AsyncMock()))
    monkeypatch.setattr(worker, "LongMemoryDocumentService", lambda _: SimpleNamespace(project=project))
    monkeypatch.setattr(worker, "HippoRAGService", hipporag)
    monkeypatch.setattr(worker.s3_manager, "get_object",
                        AsyncMock(return_value=json.dumps({"text": "x" * 500_001}).encode()))

    with pytest.raises(worker.LongMemoryDocumentTooLarge):
        await worker._execute(str(operation.id))

    assert operation.status == "failed"
    assert operation.progress["retryable"] is False
    assert operation.progress["error_code"] == "long_memory_document_too_large"
    assert "next_retry_at" not in operation.progress
    hipporag.assert_not_called()
