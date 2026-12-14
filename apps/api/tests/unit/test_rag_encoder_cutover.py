from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.core.exceptions import ConflictError
from app.models.model_registry import ModelStatus, ModelType
from app.services import model_service, rag_encoder_cutover
from app.services.vector_index_service import physical_index_name


@pytest.mark.asyncio
async def test_cutover_requires_publication_for_current_chunks_of_shared_documents(monkeypatch):
    tenant, collection, uncovered_doc = uuid4(), uuid4(), uuid4()
    session = SimpleNamespace(
        execute=AsyncMock(return_value=[(collection, "co-owned")]),
        scalar=AsyncMock(side_effect=[uncovered_doc, None]),
    )
    monkeypatch.setattr(rag_encoder_cutover, "embedding_fingerprint", lambda _: "new-fingerprint")
    candidate = SimpleNamespace(alias="new-model")

    with pytest.raises(ConflictError) as error:
        await rag_encoder_cutover.require_document_index_coverage(session, candidate, tenant_id=tenant)

    assert error.value.details["reason"] == "encoder_index_not_ready"
    sql = session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
    assert "document_collection_memberships.collection_id" in str(sql)
    assert "document_collection_memberships.tenant_id" not in str(sql)
    assert "rag_index_publications.chunks_key = coalesce(" in str(sql)
    assert "ragdocuments.status !=" in str(sql)
    assert physical_index_name("co-owned", "new-fingerprint") in sql.params.values()

    await rag_encoder_cutover.require_document_index_coverage(session, candidate, tenant_id=tenant)


@pytest.mark.asyncio
async def test_default_alias_remains_selected_until_prebuilt_encoder_is_ready(monkeypatch):
    model = model_service.Model(
        id=uuid4(), alias="replacement", type=ModelType.EMBEDDING, provider="openai",
        connector="openai_http", provider_model_name="replacement-v2", enabled=True,
        status=ModelStatus.AVAILABLE, default_for_type=False, use_for_long_memory=False,
    )
    session = SimpleNamespace(refresh=AsyncMock(), flush=AsyncMock())
    service = model_service.ModelService(session)
    service.get_by_id = AsyncMock(return_value=model)
    service._unset_default_for_type = AsyncMock()
    service._enqueue_embedding_status_reconcile = lambda *_: None
    monkeypatch.setattr(model_service, "lock_encoder_changes", AsyncMock())
    monkeypatch.setattr(model_service, "get_default_encoder", AsyncMock(return_value=SimpleNamespace(id=uuid4())))
    coverage = AsyncMock(side_effect=[ConflictError("Still indexing"), None])
    monkeypatch.setattr(model_service, "require_document_index_coverage", coverage)

    with pytest.raises(ConflictError, match="Still indexing"):
        await service.update_model(model.id, {"default_for_type": True})
    assert model.default_for_type is False
    service._unset_default_for_type.assert_not_awaited()
    session.flush.assert_not_awaited()

    await service.update_model(model.id, {"default_for_type": True})
    service._unset_default_for_type.assert_awaited_once_with(ModelType.EMBEDDING)
    assert model.default_for_type is True


@pytest.mark.asyncio
async def test_indexed_alias_rejects_encoder_identity_change_before_flushing(monkeypatch):
    model = model_service.Model(
        id=uuid4(), alias="in-use", type=ModelType.EMBEDDING, provider="openai",
        connector="openai_http", provider_model_name="deployed-v1", enabled=True,
        status=ModelStatus.AVAILABLE, default_for_type=True, use_for_long_memory=False,
    )
    session = SimpleNamespace(refresh=AsyncMock(), flush=AsyncMock(), scalar=AsyncMock(return_value=True))
    service = model_service.ModelService(session)
    service.get_by_id = AsyncMock(return_value=model)
    monkeypatch.setattr(model_service, "lock_encoder_changes", AsyncMock())

    with pytest.raises(ConflictError) as error:
        await service.update_model(model.id, {"provider_model_name": "deployed-v2"})

    assert error.value.details["reason"] == "encoder_in_use"
    assert model.provider_model_name == "deployed-v1"
    session.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_replacing_tenant_encoder_does_not_save_unready_selection(monkeypatch):
    from app.services.tenants_service import AsyncTenantsService

    tenant = SimpleNamespace(id=uuid4(), lifecycle_status="active", embedding_model_alias="old")
    candidate = SimpleNamespace(type=ModelType.EMBEDDING, status=ModelStatus.AVAILABLE, default_for_type=False)
    session = SimpleNamespace(refresh=AsyncMock())
    service = AsyncTenantsService(session)
    service.repo = SimpleNamespace(get_by_id=AsyncMock(return_value=tenant), update=AsyncMock())
    service.model_repo = SimpleNamespace(get_by_alias=AsyncMock(return_value=candidate))
    monkeypatch.setattr(rag_encoder_cutover, "lock_encoder_changes", AsyncMock())
    coverage = AsyncMock(side_effect=ConflictError("Still indexing"))
    monkeypatch.setattr(rag_encoder_cutover, "require_document_index_coverage", coverage)

    with pytest.raises(ConflictError, match="Still indexing"):
        await service.update_tenant(str(tenant.id), {"extra_embed_model": "replacement"})

    coverage.assert_awaited_once_with(session, candidate, tenant_id=tenant.id)
    service.repo.update.assert_not_awaited()
    assert tenant.embedding_model_alias == "old"
