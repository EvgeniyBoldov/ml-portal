from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.services.lifecycle_admin_service import LifecycleAdminService


@pytest.mark.asyncio
async def test_soft_delete_tenant_blocks_platform_default():
    session = AsyncMock()
    svc = LifecycleAdminService(session)

    tenant = SimpleNamespace(is_platform_default=True)
    svc._get_entity = AsyncMock(return_value=tenant)  # type: ignore[attr-defined]

    with pytest.raises(ValueError) as exc_info:
        await svc.soft_delete(
            "tenant",
            uuid4(),
            actor_id=None,
            reason=None,
            retention_days=None,
        )

    assert str(exc_info.value) == "cannot_delete_default_tenant"


@pytest.mark.asyncio
async def test_soft_delete_user_marks_deprecated_and_inactive():
    session = AsyncMock()
    svc = LifecycleAdminService(session)

    user = SimpleNamespace(
        lifecycle_status="active",
        deprecated_at=None,
        deprecated_by=None,
        deprecated_reason=None,
        retention_days=14,
        is_active=True,
    )
    svc._get_entity = AsyncMock(return_value=user)  # type: ignore[attr-defined]

    report = await svc.soft_delete(
        "user",
        uuid4(),
        actor_id=None,
        reason="test",
        retention_days=7,
    )

    assert report.lifecycle_status == "deprecated"
    assert user.lifecycle_status == "deprecated"
    assert user.is_active is False
    assert user.retention_days == 7


@pytest.mark.asyncio
async def test_soft_delete_cascade_marks_dependencies_with_root_provenance():
    session = AsyncMock()
    svc = LifecycleAdminService(session)

    root_id = uuid4()
    dependent_id = uuid4()
    tenant = SimpleNamespace(
        lifecycle_status="active",
        deprecated_at=None,
        deprecated_by=None,
        deprecated_reason=None,
        retention_days=14,
        delete_cascade=False,
        deprecated_root_kind=None,
        deprecated_root_id=None,
        is_platform_default=False,
        is_active=True,
    )
    user = SimpleNamespace(
        lifecycle_status="active",
        deprecated_at=None,
        deprecated_by=None,
        deprecated_reason=None,
        retention_days=14,
        delete_cascade=False,
        deprecated_root_kind=None,
        deprecated_root_id=None,
        is_active=True,
    )

    async def get_entity(kind, entity_id):  # type: ignore[no-untyped-def]
        if kind == "tenant" and entity_id == root_id:
            return tenant
        if kind == "user" and entity_id == dependent_id:
            return user
        return None

    svc._get_entity = AsyncMock(side_effect=get_entity)  # type: ignore[attr-defined]
    svc.get_dependencies = AsyncMock(  # type: ignore[attr-defined]
        return_value=[
            {
                "resource_type": "users",
                "entities": [{"uuid": str(dependent_id), "name": "User", "url": None}],
            }
        ]
    )

    report = await svc.soft_delete(
        "tenant",
        root_id,
        actor_id=None,
        reason="cascade",
        retention_days=9,
        cascade=True,
    )

    assert report.lifecycle_status == "deprecated"
    assert report.cascaded == {"users": 1}
    assert tenant.lifecycle_status == "deprecated"
    assert tenant.delete_cascade is True
    assert tenant.deprecated_root_kind == "tenant"
    assert tenant.deprecated_root_id == root_id
    assert user.lifecycle_status == "deprecated"
    assert user.delete_cascade is True
    assert user.deprecated_root_kind == "tenant"
    assert user.deprecated_root_id == root_id


@pytest.mark.asyncio
async def test_restore_restores_entity_and_deprecated_dependencies():
    session = AsyncMock()
    svc = LifecycleAdminService(session)

    root_id = uuid4()
    dependent_id = uuid4()
    root = SimpleNamespace(
        lifecycle_status="deprecated",
        deprecated_at=object(),
        deprecated_by=object(),
        deprecated_reason="test",
        delete_cascade=True,
        deprecated_root_kind="tenant",
        deprecated_root_id=root_id,
        is_active=False,
    )
    dependent = SimpleNamespace(
        lifecycle_status="deprecated",
        deprecated_at=object(),
        deprecated_by=object(),
        deprecated_reason="test",
        delete_cascade=True,
        deprecated_root_kind="tenant",
        deprecated_root_id=root_id,
        is_active=False,
    )

    async def get_entity(kind, entity_id):  # type: ignore[no-untyped-def]
        if entity_id == root_id:
            return root
        if entity_id == dependent_id:
            return dependent
        return None

    svc._get_entity = AsyncMock(side_effect=get_entity)  # type: ignore[attr-defined]
    svc._find_cascaded_entity_ids = AsyncMock(  # type: ignore[attr-defined]
        side_effect=lambda kind, root_kind, root_id: [dependent_id] if kind == "user" else []
    )

    report = await svc.restore("tenant", root_id)

    assert report.lifecycle_status == "active"
    assert report.restored == {"tenants": 1, "users": 1}
    assert root.lifecycle_status == "active"
    assert root.is_active is True
    assert root.delete_cascade is False
    assert root.deprecated_root_kind is None
    assert root.deprecated_root_id is None
    assert dependent.lifecycle_status == "active"
    assert dependent.is_active is True
    assert dependent.delete_cascade is False
    assert dependent.deprecated_root_kind is None
    assert dependent.deprecated_root_id is None


@pytest.mark.asyncio
async def test_hard_delete_agent_accepts_deprecated_agent(monkeypatch):
    from app.services.lifecycle_admin_service import RbacCleanupService

    agent = SimpleNamespace(id=uuid4(), lifecycle_status="deprecated")
    session = AsyncMock()
    session.get.return_value = agent
    remove_rules = AsyncMock(return_value=2)
    monkeypatch.setattr(RbacCleanupService, "remove_rules_for_resource", remove_rules)

    report = await LifecycleAdminService(session).hard_delete("agent", agent.id)

    assert report.lifecycle_status == "deleted"
    assert report.rbac_rules_removed == 2
    remove_rules.assert_awaited_once_with(resource_type="agent", resource_id=agent.id)
    session.delete.assert_awaited_once_with(agent)


@pytest.mark.asyncio
async def test_hard_delete_collection_accepts_deprecated_collection(monkeypatch):
    from app.services import lifecycle_admin_service as lifecycle_module

    collection_id = uuid4()
    collection = SimpleNamespace(
        id=collection_id,
        slug="dcplaner",
        lifecycle_status="deprecated",
        is_active=False,
    )
    session = AsyncMock()
    session.get.return_value = collection
    remove_rules = AsyncMock(return_value=1)
    monkeypatch.setattr(
        lifecycle_module.RbacCleanupService,
        "remove_rules_for_resource",
        remove_rules,
    )
    delete_collection = AsyncMock(return_value=True)
    monkeypatch.setattr(
        lifecycle_module.CollectionService, "delete_collection", delete_collection
    )
    svc = LifecycleAdminService(session)
    svc._remove_collection_from_agent_bindings = AsyncMock()  # type: ignore[attr-defined]

    report = await svc.hard_delete("collection", collection_id)

    assert report.lifecycle_status == "deleted"
    # Deprecated collections are filtered out by get_by_slug by default, so the
    # hard-delete path must opt into include_inactive=True.
    delete_collection.assert_awaited_once_with(
        "dcplaner", drop_table=True, include_inactive=True
    )


@pytest.mark.asyncio
async def test_hard_delete_collection_raises_when_delete_reports_not_found(monkeypatch):
    from app.services import lifecycle_admin_service as lifecycle_module

    collection_id = uuid4()
    collection = SimpleNamespace(id=collection_id, slug="dcplaner")
    session = AsyncMock()
    session.get.return_value = collection
    monkeypatch.setattr(
        lifecycle_module.RbacCleanupService,
        "remove_rules_for_resource",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        lifecycle_module.CollectionService,
        "delete_collection",
        AsyncMock(return_value=False),
    )
    svc = LifecycleAdminService(session)
    svc._remove_collection_from_agent_bindings = AsyncMock()  # type: ignore[attr-defined]

    with pytest.raises(ValueError) as exc_info:
        await svc.hard_delete("collection", collection_id)

    assert str(exc_info.value) == "not_found"
