from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.core.exceptions import ProtectedError
from app.models.tool_instance import ToolInstance, InstanceKind, InstancePlacement
from app.services.tool_instance_service import (
    ToolInstanceService,
    ToolInstanceError,
    LocalInstanceProtectedError,
)


def _build_instance(
    *,
    placement: str = InstancePlacement.REMOTE.value,
    instance_kind: str = InstanceKind.DATA.value,
) -> ToolInstance:
    return ToolInstance(
        id=uuid4(),
        slug=f"inst-{uuid4().hex[:8]}",
        name="Instance",
        description=None,
        instance_kind=instance_kind,
        placement=placement,
        domain="jira" if instance_kind == InstanceKind.DATA.value else "mcp",
        url="https://example.org" if placement == InstancePlacement.REMOTE.value else "",
        config={},
        is_active=True,
    )


@pytest.mark.asyncio
async def test_create_remote_instance_requires_url():
    service = ToolInstanceService(session=MagicMock())
    service.repo.get_by_slug = AsyncMock(return_value=None)
    service.repo.get_by_id = AsyncMock(return_value=None)

    with pytest.raises(ToolInstanceError, match="require non-empty url"):
        await service.create_instance(
            slug="jira-prod",
            name="Jira Prod",
            instance_kind=InstanceKind.DATA.value,
            placement=InstancePlacement.REMOTE.value,
            domain="jira",
            url="",
        )


@pytest.mark.asyncio
async def test_integration_connector_updates_endpoint_without_probing_it(monkeypatch):
    service = ToolInstanceService(session=MagicMock(flush=AsyncMock()))
    service.repo.get_by_slug = AsyncMock(return_value=None)
    service.repo.create = AsyncMock(side_effect=lambda instance: instance)
    service.repo.update = AsyncMock(side_effect=lambda instance: instance)
    http_client = MagicMock()
    monkeypatch.setattr("httpx.AsyncClient", http_client)
    endpoint = "https://clouds.example.test/api/v1/integrations/assignments/events"

    instance = await service.create_instance(
        slug="clouds-bot",
        name="Clouds Bot",
        connector_type="integration",
        url=endpoint,
    )
    assert instance.connector_type == "integration"
    assert instance.instance_kind == "service"
    assert instance.placement == "remote"
    assert instance.connector_subtype is None
    assert instance.url == endpoint

    service.get_instance = AsyncMock(return_value=instance)
    result = await service.health.check_health(instance.id)
    assert result.status == "unknown"
    http_client.assert_not_called()

    with pytest.raises(ToolInstanceError, match="absolute HTTP"):
        await service.update_instance(instance.id, url="https://user:secret@clouds.example.test/events")
    assert instance.url == endpoint

    updated = await service.update_instance(
        instance.id, instance_kind="service", url="http://clouds:8080/events"
    )
    assert updated.url == "http://clouds:8080/events"
    assert updated.connector_type == "integration"


@pytest.mark.asyncio
async def test_create_manual_local_instance_is_blocked():
    service = ToolInstanceService(session=MagicMock())
    service.repo.get_by_slug = AsyncMock(return_value=None)
    service.repo.get_by_id = AsyncMock(return_value=None)

    with pytest.raises(LocalInstanceProtectedError):
        await service.create_instance(
            slug="collection-tickets",
            name="Collection tickets",
            instance_kind=InstanceKind.DATA.value,
            placement=InstancePlacement.LOCAL.value,
            domain="collection.table",
            url="",
        )


@pytest.mark.asyncio
async def test_create_data_instance_validates_access_via_service():
    service = ToolInstanceService(session=MagicMock())
    service.repo.get_by_slug = AsyncMock(return_value=None)

    service_repo_target = _build_instance(
        placement=InstancePlacement.REMOTE.value,
        instance_kind=InstanceKind.SERVICE.value,
    )
    service.repo.get_by_id = AsyncMock(return_value=service_repo_target)
    service.repo.create = AsyncMock(side_effect=lambda instance: instance)

    created = await service.create_instance(
        slug="jira-prod",
        name="Jira Prod",
        instance_kind=InstanceKind.DATA.value,
        placement=InstancePlacement.REMOTE.value,
        domain="jira",
        url="https://jira.prod.local",
        access_via_instance_id=service_repo_target.id,
    )

    assert created.access_via_instance_id == service_repo_target.id


@pytest.mark.asyncio
async def test_update_local_instance_is_blocked():
    service = ToolInstanceService(session=MagicMock())
    local_instance = _build_instance(
        placement=InstancePlacement.LOCAL.value,
        instance_kind=InstanceKind.DATA.value,
    )
    service.get_instance = AsyncMock(return_value=local_instance)

    with pytest.raises(LocalInstanceProtectedError):
        await service.update_instance(local_instance.id, name="New Name")


@pytest.mark.asyncio
async def test_delete_local_instance_is_blocked():
    service = ToolInstanceService(session=MagicMock())
    local_instance = _build_instance(
        placement=InstancePlacement.LOCAL.value,
        instance_kind=InstanceKind.DATA.value,
    )
    service.get_instance = AsyncMock(return_value=local_instance)
    service.repo.delete = AsyncMock()

    with pytest.raises(LocalInstanceProtectedError):
        await service.delete_instance(local_instance.id)


@pytest.mark.asyncio
async def test_delete_instance_bound_to_collection_is_blocked():
    # collections.data_instance_id is a RESTRICT FK — deleting the instance
    # while collections still reference it must fail with a 409 naming the
    # blocking collections, not a raw IntegrityError (HTTP 500).
    session = MagicMock()
    session.execute = AsyncMock(return_value=SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: ["dcplaner", "tickets"])
    ))
    service = ToolInstanceService(session=session)
    instance = _build_instance(
        placement=InstancePlacement.REMOTE.value,
        instance_kind=InstanceKind.DATA.value,
    )
    service.get_instance = AsyncMock(return_value=instance)
    service.repo.delete = AsyncMock()

    with pytest.raises(ProtectedError, match="dcplaner, tickets"):
        await service.delete_instance(instance.id)

    service.repo.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_unbound_instance_succeeds():
    session = MagicMock()
    session.execute = AsyncMock(return_value=SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [])
    ))
    service = ToolInstanceService(session=session)
    instance = _build_instance(
        placement=InstancePlacement.REMOTE.value,
        instance_kind=InstanceKind.DATA.value,
    )
    service.get_instance = AsyncMock(return_value=instance)
    service.repo.delete = AsyncMock()

    await service.delete_instance(instance.id)

    service.repo.delete.assert_awaited_once_with(instance)


@pytest.mark.asyncio
async def test_delete_instance_removes_its_discovered_tools():
    # discovered_tools.provider_instance_id declares an ON DELETE CASCADE FK,
    # but the constraint is missing from the live schema, so deleting an MCP
    # provider would orphan its discovered tools (rescan cleanup won't remove
    # them either, since they carry a risk_level). delete_instance must drop
    # them explicitly.
    session = MagicMock()
    session.execute = AsyncMock(side_effect=[
        SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [])),
        SimpleNamespace(rowcount=3),
    ])
    service = ToolInstanceService(session=session)
    instance = _build_instance(
        placement=InstancePlacement.REMOTE.value,
        instance_kind=InstanceKind.DATA.value,
    )
    service.get_instance = AsyncMock(return_value=instance)
    service.repo.delete = AsyncMock()

    await service.delete_instance(instance.id)

    # First execute: collection-binding check. Second: discovered-tools delete.
    assert session.execute.await_count == 2
    delete_sql = str(session.execute.await_args_list[1].args[0])
    assert "discovered_tools" in delete_sql
    assert "provider_instance_id" in delete_sql
    service.repo.delete.assert_awaited_once_with(instance)


@pytest.mark.asyncio
async def test_remote_data_instance_without_access_binding_is_not_ready():
    service = ToolInstanceService(session=MagicMock())
    instance = _build_instance(
        placement=InstancePlacement.REMOTE.value,
        instance_kind=InstanceKind.DATA.value,
    )
    instance.url = ""
    service._resolve_bound_collection = AsyncMock(return_value=None)

    ready, reason, semantic_source = await service.evaluate_instance_readiness(instance)

    assert ready is False
    assert reason == "missing_access_binding"
    assert semantic_source == "none"


@pytest.mark.asyncio
async def test_local_collection_instance_uses_derived_semantic_source():
    service = ToolInstanceService(session=MagicMock())
    instance = _build_instance(
        placement=InstancePlacement.LOCAL.value,
        instance_kind=InstanceKind.DATA.value,
    )
    instance.domain = "collection.table"
    instance.config = {"collection_id": str(uuid4())}
    service._resolve_bound_collection = AsyncMock(return_value=MagicMock())

    ready, reason, semantic_source = await service.evaluate_instance_readiness(instance)

    assert ready is True
    assert reason == "ready"
    assert semantic_source == "derived_collection"


@pytest.mark.asyncio
async def test_ensure_local_service_instances_create_when_missing():
    service = ToolInstanceService(session=MagicMock())
    service.repo.get_by_slug = AsyncMock(return_value=None)
    service.repo.create = AsyncMock(side_effect=lambda instance: instance)
    service.repo.update = AsyncMock(side_effect=lambda instance: instance)

    table_instance, document_instance, template_instance, created, updated = await service.ensure_local_service_instances()

    assert created == 3
    assert updated == 0
    assert table_instance.slug == service.LOCAL_TABLE_SERVICE_SLUG
    assert document_instance.slug == service.LOCAL_DOCUMENT_SERVICE_SLUG
    assert template_instance.slug == service.LOCAL_TEMPLATE_SERVICE_SLUG
    assert table_instance.instance_kind == InstanceKind.SERVICE.value
    assert document_instance.instance_kind == InstanceKind.SERVICE.value
    assert table_instance.placement == InstancePlacement.LOCAL.value
    assert document_instance.placement == InstancePlacement.LOCAL.value
    assert table_instance.is_active is True
    assert document_instance.is_active is True
    assert template_instance.is_active is True


@pytest.mark.asyncio
async def test_ensure_local_service_instances_normalize_existing():
    service = ToolInstanceService(session=MagicMock())
    table_existing = _build_instance(
        placement=InstancePlacement.REMOTE.value,
        instance_kind=InstanceKind.DATA.value,
    )
    document_existing = _build_instance(
        placement=InstancePlacement.REMOTE.value,
        instance_kind=InstanceKind.DATA.value,
    )
    table_existing.slug = service.LOCAL_TABLE_SERVICE_SLUG
    table_existing.is_active = False
    table_existing.health_status = "unknown"
    table_existing.domain = "rag"
    document_existing.slug = service.LOCAL_DOCUMENT_SERVICE_SLUG
    document_existing.is_active = False
    document_existing.health_status = "unknown"
    document_existing.domain = "rag"
    template_existing = _build_instance(
        placement=InstancePlacement.REMOTE.value,
        instance_kind=InstanceKind.DATA.value,
    )
    template_existing.slug = service.LOCAL_TEMPLATE_SERVICE_SLUG
    template_existing.is_active = False
    template_existing.health_status = "unknown"
    template_existing.domain = "rag"
    service.repo.get_by_slug = AsyncMock(side_effect=[table_existing, document_existing, template_existing])
    service.repo.update = AsyncMock(side_effect=lambda instance: instance)

    table_instance, document_instance, template_instance, created, updated = await service.ensure_local_service_instances()

    assert created == 0
    assert updated == 3
    assert table_instance.instance_kind == InstanceKind.SERVICE.value
    assert document_instance.instance_kind == InstanceKind.SERVICE.value
    assert table_instance.placement == InstancePlacement.LOCAL.value
    assert document_instance.placement == InstancePlacement.LOCAL.value
    assert table_instance.domain == "collection.table"
    assert document_instance.domain == "collection.document"
    assert template_instance.domain == "collection.template"
    assert table_instance.is_active is True
    assert document_instance.is_active is True
    assert table_instance.health_status == "healthy"
    assert document_instance.health_status == "healthy"
    assert template_instance.health_status == "healthy"


@pytest.mark.asyncio
async def test_model_instance_cannot_repoint_an_indexed_encoder():
    from app.core.exceptions import ConflictError

    session = MagicMock(execute=AsyncMock(), scalars=AsyncMock(return_value=[SimpleNamespace(alias="in-use")]),
                        scalar=AsyncMock(return_value=True), flush=AsyncMock())
    service = ToolInstanceService(session)
    instance = _build_instance(instance_kind=InstanceKind.SERVICE.value)
    instance.connector_type = "model"
    instance.domain = "llm"
    service.get_instance = AsyncMock(return_value=instance)

    with pytest.raises(ConflictError) as error:
        await service.update_instance(instance.id, url="https://new.example.org")

    assert error.value.details == {"model_alias": "in-use", "reason": "encoder_in_use"}
    assert instance.url == "https://example.org"
    session.flush.assert_not_awaited()
