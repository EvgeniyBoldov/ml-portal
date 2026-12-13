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
    monkeypatch.setattr("app.workers.tasks_rag_ingest.cleanup_document_artifacts.delay", Mock())

    await endpoint(str(document.id), session, SimpleNamespace(), repo_factory)

    effects.enqueue.assert_awaited_once_with(document.id, action, automatic=True)
    effects.dispatch.assert_called_once_with(operation)
    order = [call[0] for call in effects.mock_calls]
    assert order.index("enqueue") < order.index("commit") < order.index("dispatch")
    if endpoint is lifecycle.delete_rag_document:
        assert order.index("enqueue") < order.index("delete_document") < order.index("commit")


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
