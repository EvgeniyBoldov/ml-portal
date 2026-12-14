from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.models.model_registry import ModelType
from app.core.exceptions import ConflictError
from app.services.model_service import ModelService


@pytest.mark.parametrize("data", [
    {"type": "llm_chat"},
    {"type": "embedding", "enabled": False},
    {"type": "embedding", "status": "unavailable"},
])
def test_long_memory_rejects_unusable_encoders(data):
    with pytest.raises(ValueError):
        ModelService._validate_long_memory_encoder(data)


@pytest.mark.asyncio
async def test_switch_preserves_selection_until_rebuild_is_published(monkeypatch):
    from app.repositories.long_memory_config_repository import LongMemoryConfigRepository
    session = AsyncMock()
    model = SimpleNamespace(id=uuid4(), alias="encoder", type=ModelType.EMBEDDING,
        provider="local", connector="local_emb_http", base_url="http://encoder",
        instance_id=None, extra_config={}, enabled=True, status="available",
        default_for_type=False, use_for_long_memory=False)
    service = ModelService(session)
    service.get_by_id = AsyncMock(return_value=model)
    monkeypatch.setattr(service, "_enqueue_embedding_status_reconcile", lambda *args: None)
    select = AsyncMock()
    request = AsyncMock()
    monkeypatch.setattr(LongMemoryConfigRepository, "select_encoder", select)
    monkeypatch.setattr(LongMemoryConfigRepository, "request_reindex", request)
    await service.update_model(model.id, {"use_for_long_memory": True})
    assert model.use_for_long_memory is False
    assert model.default_for_type is False
    select.assert_not_awaited()
    request.assert_awaited_once_with(model.id)
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_default_embedding_change_does_not_select_long_memory(monkeypatch):
    from app.repositories.long_memory_config_repository import LongMemoryConfigRepository
    session = AsyncMock()
    model = SimpleNamespace(id=uuid4(), alias="encoder", type=ModelType.EMBEDDING,
        provider="local", connector="local_emb_http", base_url="http://encoder",
        instance_id=None, extra_config={}, enabled=True, status="available",
        default_for_type=False, use_for_long_memory=False)
    service = ModelService(session)
    service.get_by_id = AsyncMock(return_value=model)
    service._unset_default_for_type = AsyncMock()
    monkeypatch.setattr(service, "_enqueue_embedding_status_reconcile", lambda *args: None)
    request = AsyncMock()
    monkeypatch.setattr(LongMemoryConfigRepository, "request_reindex", request)
    await service.update_model(model.id, {"default_for_type": True})
    request.assert_not_awaited()
    assert model.use_for_long_memory is False


def test_dispatch_happens_after_outer_commit_and_never_after_rollback(monkeypatch):
    from unittest.mock import Mock
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.workers.tasks_hipporag_document import reconcile_long_memory_reindex

    dispatch = Mock()
    monkeypatch.setattr(reconcile_long_memory_reindex, "delay", dispatch)
    with Session(create_engine("sqlite://")) as session:
        session.begin()
        session.info["long_memory_reindex"] = True
        with session.begin_nested():
            pass
        dispatch.assert_not_called()
        session.commit()
        dispatch.assert_called_once()
        session.begin()
        session.info["long_memory_reindex"] = True
        session.rollback()
        session.begin()
        session.commit()
        dispatch.assert_called_once()


@pytest.mark.asyncio
async def test_health_manifest_changes_do_not_rebuild_long_memory(monkeypatch):
    from app.repositories.long_memory_config_repository import LongMemoryConfigRepository
    session = AsyncMock()
    model = SimpleNamespace(id=uuid4(), alias="encoder", type=ModelType.EMBEDDING,
        provider="local", provider_model_name="bge-m3", connector="local_emb_http", base_url="http://encoder",
        instance_id=None, extra_config={}, enabled=True, status="available", model_version="v1",
        embedding_dimensions=1024, max_input_tokens=8192, vector_normalized=True,
        default_for_type=False, use_for_long_memory=True)
    service = ModelService(session)
    service.get_by_id = AsyncMock(return_value=model)
    monkeypatch.setattr(service, "_enqueue_embedding_status_reconcile", lambda *args: None)
    request = AsyncMock()
    monkeypatch.setattr(LongMemoryConfigRepository, "request_reindex", request)
    await service.update_model(model.id, {"extra_config": {"manifest": {"_health": {"latency_ms": 32}}}})
    request.assert_not_awaited()
    with pytest.raises(ConflictError):
        await service.update_model(model.id, {"embedding_dimensions": 384})
    request.assert_not_awaited()


@pytest.mark.parametrize('build_succeeds', [False, True])
def test_rebuild_publishes_model_selection_only_when_worker_succeeds(monkeypatch, build_succeeds):
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone

    from app.workers import tasks_hipporag_document as worker

    model_id, request_id = uuid4(), uuid4()
    row = {'model_id': model_id, 'id': request_id, 'created_at': datetime.now(timezone.utc)}
    session = SimpleNamespace(scalar=AsyncMock(return_value=True), commit=AsyncMock(), execute=AsyncMock(
        return_value=SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: row))))

    @asynccontextmanager
    async def session_scope():
        yield session

    events = []

    async def build(*, model_id):
        events.append(('build', model_id))
        if not build_succeeds:
            raise RuntimeError('graph build failed')
        return {'indexes': {'company': 'new'}}

    async def select(selected_id):
        events.append(('select', selected_id))

    monkeypatch.setattr(worker, 'get_worker_session', session_scope)
    monkeypatch.setattr(worker, 'HippoRAGService', lambda _: SimpleNamespace(reindex_embeddings=build))
    monkeypatch.setattr(worker, 'LongMemoryConfigRepository', lambda _: SimpleNamespace(select_encoder=select))
    result = worker.reconcile_long_memory_reindex.run()

    assert result == {'status': 'completed' if build_succeeds else 'failed', 'request_id': str(request_id)}
    assert events == ([('build', model_id), ('select', model_id)] if build_succeeds else [('build', model_id)])
    session.commit.assert_awaited_once()
