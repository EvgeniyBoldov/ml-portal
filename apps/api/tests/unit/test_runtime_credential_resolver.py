from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.agents.contracts import OperationCredentialContext
from app.agents.credential_resolver import CredentialsUnavailableError, RuntimeCredentialResolver
from app.models.tool_instance import ToolInstance


def _remote_instance() -> ToolInstance:
    return ToolInstance(
        id=uuid4(),
        slug="remote-instance",
        name="Remote Instance",
        description="Remote",
        instance_kind="data",
        placement="remote",
        domain="netbox",
        url="http://example.test",
        config={},
        is_active=True,
    )


def _local_instance() -> ToolInstance:
    return ToolInstance(
        id=uuid4(),
        slug="local-instance",
        name="Local Instance",
        description="Local",
        instance_kind="data",
        placement="local",
        domain="collection.table",
        url="",
        config={},
        is_active=True,
    )


@pytest.mark.asyncio
async def test_runtime_credential_resolver_uses_risk_strategy_without_broker():
    service = SimpleNamespace(
        resolve_credentials=AsyncMock(
            return_value=SimpleNamespace(
                auth_type="token",
                payload={"token": "platform-token"},
                credential_id=uuid4(),
                owner_type="platform",
            )
        )
    )
    resolver = RuntimeCredentialResolver(service, mcp_credential_broker_enabled=False)

    context = await resolver.resolve_for_execution(
        _remote_instance(),
        user_id=uuid4(),
        tenant_id=uuid4(),
        is_risky=True,
    )

    assert context is not None
    service.resolve_credentials.assert_awaited_once()
    call = service.resolve_credentials.await_args
    assert call.kwargs["strategy"] == "USER_ONLY"


@pytest.mark.asyncio
async def test_runtime_credential_resolver_uses_risk_strategy_with_broker():
    cred_id = uuid4()
    service = SimpleNamespace(
        resolve_credential_reference=AsyncMock(
            return_value=SimpleNamespace(
                auth_type="token",
                credential_id=cred_id,
                owner_type="platform",
            )
        ),
        get_decrypted_credentials=AsyncMock(
            return_value=SimpleNamespace(payload={"username": "demo", "password": "secret"})
        ),
    )
    resolver = RuntimeCredentialResolver(service, mcp_credential_broker_enabled=True)

    context = await resolver.resolve_for_execution(
        _remote_instance(),
        user_id=uuid4(),
        tenant_id=uuid4(),
        is_risky=False,
    )

    assert context is not None
    assert context.payload == {}
    assert context.owner_type == "platform"
    service.resolve_credential_reference.assert_awaited_once()
    service.get_decrypted_credentials.assert_not_awaited()
    call = service.resolve_credential_reference.await_args
    assert call.kwargs["strategy"] == "USER_FIRST"


@pytest.mark.asyncio
async def test_runtime_credential_resolver_skips_local_instance():
    service = SimpleNamespace(
        resolve_credentials=AsyncMock(),
        resolve_credential_reference=AsyncMock(),
    )
    resolver = RuntimeCredentialResolver(service, mcp_credential_broker_enabled=False)

    context = await resolver.resolve_for_execution(
        _local_instance(),
        user_id=uuid4(),
        tenant_id=uuid4(),
    )

    assert context is None
    service.resolve_credentials.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_credential_resolver_raises_for_strict_missing_credentials():
    service = SimpleNamespace(
        resolve_credentials=AsyncMock(return_value=None),
        resolve_credential_reference=AsyncMock(return_value=None),
    )
    resolver = RuntimeCredentialResolver(service, mcp_credential_broker_enabled=False)

    with pytest.raises(CredentialsUnavailableError, match="requires user credentials"):
        await resolver.resolve_for_execution(
            _remote_instance(),
            user_id=uuid4(),
            tenant_id=uuid4(),
            tool_slug="instance.netbox.delete",
            operation="netbox.delete",
            is_risky=True,
        )


def _override_context(token: str = "run-override-token") -> OperationCredentialContext:
    return OperationCredentialContext(
        auth_type="bearer",
        payload={"token": token},
        credential_id="run-override",
        owner_type="run",
    )


def _resolver_with_overrides(
    *,
    slug: str,
    override: OperationCredentialContext,
    broker: bool = False,
) -> RuntimeCredentialResolver:
    service = SimpleNamespace(
        resolve_credentials=AsyncMock(return_value=None),
        resolve_credential_reference=AsyncMock(return_value=None),
    )
    return RuntimeCredentialResolver(
        service,
        mcp_credential_broker_enabled=broker,
        run_overrides={slug: override},
    )


@pytest.mark.asyncio
async def test_run_override_wins_over_stored_credential_cascade():
    instance = _remote_instance()
    override = _override_context()
    resolver = _resolver_with_overrides(slug=instance.slug, override=override)

    context = await resolver.resolve_for_execution(
        instance,
        user_id=uuid4(),
        tenant_id=uuid4(),
        tool_slug="instance.remote-instance.netbox.get",
        operation="netbox.get",
        is_risky=False,
    )
    assert context is not None
    assert context == override
    # The stored-credential cascade must not be consulted.
    resolver.credential_service.resolve_credentials.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_override_satisfies_risky_user_only_operation():
    """A run override must satisfy even a risky op that would otherwise demand
    USER_ONLY stored credentials."""
    instance = _remote_instance()
    override = _override_context()
    resolver = _resolver_with_overrides(slug=instance.slug, override=override)

    context = await resolver.resolve_for_execution(
        instance,
        user_id=uuid4(),
        tenant_id=uuid4(),
        tool_slug="instance.remote-instance.netbox.update",
        operation="netbox.update",
        is_risky=True,
    )
    assert context is not None
    assert context == override
    resolver.credential_service.resolve_credentials.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_override_wins_over_broker_path():
    """When the MCP credential broker is enabled, a run override must still
    win and bypass the broker reference resolution."""
    instance = _remote_instance()
    override = _override_context()
    resolver = _resolver_with_overrides(slug=instance.slug, override=override, broker=True)

    context = await resolver.resolve_for_execution(
        instance,
        user_id=uuid4(),
        tenant_id=uuid4(),
        tool_slug="instance.remote-instance.netbox.get",
        operation="netbox.get",
        is_risky=False,
    )
    assert context is not None
    assert context == override
    resolver.credential_service.resolve_credential_reference.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_override_for_other_slug_is_ignored():
    """An override bound to a different slug must not leak into this instance."""
    instance = _remote_instance()
    resolver = _resolver_with_overrides(
        slug="other-instance",
        override=_override_context(),
    )
    service = resolver.credential_service

    context = await resolver.resolve_for_execution(
        instance,
        user_id=uuid4(),
        tenant_id=uuid4(),
        tool_slug="instance.remote-instance.netbox.get",
        operation="netbox.get",
        is_risky=False,
    )
    assert context is None
    service.resolve_credentials.assert_awaited_once()
