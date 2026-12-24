"""Tests for direct-mode (native external) MCP connection.

Covers the two layers of transport authentication and the argument
sanitization that keeps platform routing fields away from native servers:

1. ``mcp_direct_auth`` header-mapping helpers (static provider credential +
   per-run named-header credentials).
2. ``DirectOperationExecutor`` direct branch: argument stripping, auth-header
   assembly, per-auth session-cache isolation and secret redaction.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.agents.context import RuntimeDependencies, ToolContext, ToolCall, ToolResult
from app.agents.contracts import (
    OperationCredentialContext,
    ProviderExecutionTarget,
)
from app.agents.operation_executor import (
    DirectOperationExecutor,
    _UnifiedToolCall,
    _unified_call_secrets,
)
from app.agents.runtime_graph import (
    OperationExecutionBinding,
    OperationRuntimeContext,
    RuntimeExecutionGraph,
)
from app.services.mcp_direct_auth import (
    MCP_CONNECTION_MODE_ADAPTER,
    MCP_CONNECTION_MODE_DIRECT,
    auth_header_secret_values,
    is_direct_mcp_provider,
    mcp_connection_mode,
    run_credential_headers,
    transport_auth_headers,
)


# ── mcp_direct_auth helpers ──────────────────────────────────────────────


def test_mcp_connection_mode_defaults_to_adapter_and_normalizes():
    assert mcp_connection_mode(SimpleNamespace(mcp_connection_mode="direct")) == "direct"
    assert mcp_connection_mode(SimpleNamespace(mcp_connection_mode="ADAPTER")) == "adapter"
    assert mcp_connection_mode(SimpleNamespace(mcp_connection_mode=None)) == "adapter"
    assert mcp_connection_mode(SimpleNamespace()) == "adapter"
    # Unknown / malformed values fall back to the safe default.
    assert mcp_connection_mode(SimpleNamespace(mcp_connection_mode="bogus")) == "adapter"


def test_is_direct_mcp_provider():
    assert is_direct_mcp_provider(SimpleNamespace(mcp_connection_mode="direct")) is True
    assert is_direct_mcp_provider(SimpleNamespace(mcp_connection_mode="adapter")) is False
    assert is_direct_mcp_provider(SimpleNamespace()) is False


def test_transport_auth_headers_bearer_and_token_and_api_key():
    assert transport_auth_headers("bearer", {"access_token": "abc"}) == {
        "Authorization": "Bearer abc"
    }
    assert transport_auth_headers("token", {"token": "xyz"}) == {
        "Authorization": "Bearer xyz"
    }
    assert transport_auth_headers("api_key", {"api_key": "k1"}) == {
        "Authorization": "Bearer k1"
    }


def test_transport_auth_headers_basic():
    headers = transport_auth_headers("basic", {"username": "u", "password": "p"})
    assert headers["Authorization"].startswith("Basic ")
    import base64

    decoded = base64.b64decode(headers["Authorization"].split(" ", 1)[1]).decode()
    assert decoded == "u:p"


def test_transport_auth_headers_empty_when_no_secret():
    assert transport_auth_headers("bearer", {}) == {}
    assert transport_auth_headers("bearer", {"access_token": "  "}) == {}
    assert transport_auth_headers("basic", {"username": "", "password": "p"}) == {}
    assert transport_auth_headers("", {"token": "x"}) == {"Authorization": "Bearer x"}


def test_run_credential_headers_maps_payload_header_name():
    assert run_credential_headers("token", {"token": "v", "header": "X-Action-Token"}) == {
        "X-Action-Token": "v"
    }
    # access_token / api_key are accepted as the value source too.
    assert run_credential_headers("token", {"access_token": "v", "header": "X-Tok"}) == {
        "X-Tok": "v"
    }


def test_run_credential_headers_rejects_missing_header():
    with pytest.raises(ValueError) as exc:
        run_credential_headers("token", {"token": "SUPER-SECRET-TOKEN"})
    assert "header" in str(exc.value)
    # The secret must never leak into the error message.
    assert "SUPER-SECRET-TOKEN" not in str(exc.value)


def test_run_credential_headers_rejects_invalid_header_name():
    # CRLF injection attempt must be rejected.
    with pytest.raises(ValueError):
        run_credential_headers("token", {"token": "v", "header": "X-Bad\r\nInjected: 1"})
    with pytest.raises(ValueError):
        run_credential_headers("token", {"token": "v", "header": "not a header"})


@pytest.mark.parametrize("header", ["Mcp-Session-Id", "MCP-Protocol-Version"])
def test_run_credential_headers_rejects_transport_metadata(header):
    with pytest.raises(ValueError, match="MCP session or protocol headers"):
        run_credential_headers("token", {"token": "v", "header": header})


def test_run_credential_headers_rejects_missing_or_empty_token():
    with pytest.raises(ValueError) as exc:
        run_credential_headers("token", {"header": "X-Action-Token"})
    assert "token" in str(exc.value)
    with pytest.raises(ValueError):
        run_credential_headers("token", {"token": "   ", "header": "X-Action-Token"})


def test_run_credential_headers_rejects_token_with_line_breaks():
    with pytest.raises(ValueError):
        run_credential_headers("token", {"token": "a\nb", "header": "X-Action-Token"})


def test_auth_header_secret_values_returns_all_values():
    assert auth_header_secret_values({"Authorization": "Bearer s", "X-Action-Token": "t"}) == (
        "Bearer s",
        "t",
    )
    assert auth_header_secret_values({}) == ()


# ── executor: argument sanitization ──────────────────────────────────────


def _direct_target(**overrides) -> ProviderExecutionTarget:
    base = dict(
        operation_slug="dcplaner.search_job_cards",
        provider_type="mcp",
        provider_instance_id=str(uuid4()),
        provider_instance_slug="dcplaner-mcp",
        provider_url="http://dcplaner:8005/api/v1/mcp",
        data_instance_id=str(uuid4()),
        data_instance_slug="dcplaner-api",
        mcp_tool_name="search_job_cards",
        mcp_connection_mode="direct",
        credential_policy="not_required",
    )
    base.update(overrides)
    return ProviderExecutionTarget(**base)


def test_merge_direct_mcp_args_strips_platform_routing_and_internal_fields():
    target = _direct_target()
    ctx = ToolContext(tenant_id=uuid4(), user_id=uuid4())
    args = {
        "collection_slug": "dcplaner",
        "collection_id": str(uuid4()),
        "instance_context": {"credential_access": {"token": "secret"}},
        "credential_access": {"token": "secret"},
        "credentials": {"token": "secret"},
        "auth_type": "bearer",
        "query": "rack-12",
        "limit": 10,
    }

    merged = DirectOperationExecutor._merge_direct_mcp_args(target, args, ctx)

    # Platform routing + internal runtime fields must never reach the provider.
    for key in ("collection_slug", "collection_id", "instance_context",
                "credential_access", "credentials", "auth_type"):
        assert key not in merged
    # Public tool arguments are preserved verbatim.
    assert merged["query"] == "rack-12"
    assert merged["limit"] == 10
    # The input dict must not be mutated.
    assert "collection_slug" in args


def test_merge_direct_mcp_args_keeps_public_url_and_token_arguments():
    # A native tool may legitimately accept url/token as public arguments;
    # only the platform-internal keys are stripped.
    target = _direct_target()
    ctx = ToolContext(tenant_id=uuid4(), user_id=uuid4())
    merged = DirectOperationExecutor._merge_direct_mcp_args(
        target, {"url": "http://x", "token": "public"}, ctx
    )
    assert merged == {"url": "http://x", "token": "public"}


# ── executor: auth-header assembly ───────────────────────────────────────


def _fake_session_factory(session=None):
    @asynccontextmanager
    async def _factory():
        yield session if session is not None else SimpleNamespace()

    return _factory


def _patch_credential_service(monkeypatch, result):
    """Replace CredentialService with a stub returning ``result``."""
    import app.services.credential_service as cs

    class _Stub:
        def __init__(self, session):
            self.session = session

        async def resolve_credentials(self, instance_id, strategy, user_id, tenant_id):
            return result

    monkeypatch.setattr(cs, "CredentialService", _Stub)


@pytest.mark.asyncio
async def test_build_direct_auth_headers_combines_transport_and_run_headers(monkeypatch):
    from app.services.credential_service import DecryptedCredentials

    provider_id = str(uuid4())
    target = _direct_target(provider_instance_id=provider_id)
    ctx = ToolContext(tenant_id=uuid4(), user_id=uuid4())
    ctx.set_runtime_deps(RuntimeDependencies(session_factory=_fake_session_factory()))
    ctx.extra["run_credential_overrides"] = {
        "dcplaner-mcp": OperationCredentialContext(
            auth_type="token",
            payload={"token": "chat-token", "header": "X-Action-Token"},
            credential_id="run:1",
            owner_type="run",
        )
    }
    _patch_credential_service(
        monkeypatch,
        DecryptedCredentials(
            auth_type="bearer",
            payload={"access_token": "static-bearer"},
            credential_id=uuid4(),
            owner_type="platform",
        ),
    )

    headers = await DirectOperationExecutor()._build_direct_auth_headers(target, ctx)

    assert headers == {
        "Authorization": "Bearer static-bearer",
        "X-Action-Token": "chat-token",
    }


@pytest.mark.asyncio
async def test_build_direct_auth_headers_missing_transport_credential_only_adds_run_header(monkeypatch):
    target = _direct_target(provider_instance_id=str(uuid4()))
    ctx = ToolContext(tenant_id=uuid4(), user_id=uuid4())
    ctx.set_runtime_deps(RuntimeDependencies(session_factory=_fake_session_factory()))
    ctx.extra["run_credential_overrides"] = {
        "dcplaner-mcp": OperationCredentialContext(
            auth_type="token",
            payload={"token": "chat-token", "header": "X-Action-Token"},
            credential_id="run:1",
            owner_type="run",
        )
    }
    _patch_credential_service(monkeypatch, None)

    headers = await DirectOperationExecutor()._build_direct_auth_headers(target, ctx)

    # Missing static credential must not block the per-chat header.
    assert headers == {"X-Action-Token": "chat-token"}


@pytest.mark.asyncio
async def test_build_direct_auth_headers_no_provider_credential_and_no_override(monkeypatch):
    target = _direct_target(provider_instance_id=str(uuid4()))
    ctx = ToolContext(tenant_id=uuid4(), user_id=uuid4())
    ctx.set_runtime_deps(RuntimeDependencies(session_factory=_fake_session_factory()))
    _patch_credential_service(monkeypatch, None)

    headers = await DirectOperationExecutor()._build_direct_auth_headers(target, ctx)
    assert headers == {}


@pytest.mark.asyncio
async def test_build_direct_auth_headers_malformed_run_override_raises_secret_free(monkeypatch):
    target = _direct_target(provider_instance_id=str(uuid4()))
    ctx = ToolContext(tenant_id=uuid4(), user_id=uuid4())
    ctx.set_runtime_deps(RuntimeDependencies(session_factory=_fake_session_factory()))
    ctx.extra["run_credential_overrides"] = {
        "dcplaner-mcp": OperationCredentialContext(
            auth_type="token",
            payload={"token": "super-secret"},  # missing 'header'
            credential_id="run:1",
            owner_type="run",
        )
    }
    _patch_credential_service(monkeypatch, None)

    with pytest.raises(ValueError) as exc:
        await DirectOperationExecutor()._build_direct_auth_headers(target, ctx)
    assert "super-secret" not in str(exc.value)


@pytest.mark.asyncio
async def test_build_direct_auth_headers_override_matched_by_provider_slug_not_data_instance(monkeypatch):
    # The run override is keyed by the provider slug (dcplaner-mcp), while the
    # data instance has a different slug. The executor must match the provider.
    target = _direct_target(
        provider_instance_slug="dcplaner-mcp",
        data_instance_slug="dcplaner-data",
    )
    ctx = ToolContext(tenant_id=uuid4(), user_id=uuid4())
    ctx.set_runtime_deps(RuntimeDependencies(session_factory=_fake_session_factory()))
    _patch_credential_service(monkeypatch, None)
    ctx.extra["run_credential_overrides"] = {
        "dcplaner-data": OperationCredentialContext(  # wrong key: data instance slug
            auth_type="token",
            payload={"token": "wrong", "header": "X-Action-Token"},
            credential_id="run:1",
            owner_type="run",
        ),
        "dcplaner-mcp": OperationCredentialContext(  # correct key: provider slug
            auth_type="token",
            payload={"token": "right", "header": "X-Action-Token"},
            credential_id="run:2",
            owner_type="run",
        ),
    }

    headers = await DirectOperationExecutor()._build_direct_auth_headers(target, ctx)
    assert headers.get("X-Action-Token") == "right"


# ── executor: session-cache isolation ────────────────────────────────────


def test_mcp_session_cache_key_isolated_per_auth_identity():
    url = "http://dcplaner:8005/api/v1/mcp"
    adapter_key = DirectOperationExecutor._mcp_session_cache_key(url, None)
    assert adapter_key == url  # adapter mode keeps the plain URL key

    headers_a = {"Authorization": "Bearer a", "X-Action-Token": "chat-1"}
    headers_b = {"Authorization": "Bearer a", "X-Action-Token": "chat-2"}
    key_a = DirectOperationExecutor._mcp_session_cache_key(url, headers_a)
    key_b = DirectOperationExecutor._mcp_session_cache_key(url, headers_b)
    key_a2 = DirectOperationExecutor._mcp_session_cache_key(url, headers_a)

    assert key_a != key_b  # different per-chat tokens → isolated sessions
    assert key_a == key_a2  # deterministic for identical headers
    assert key_a.startswith(url)
    # The raw secret must not appear in the cache key.
    assert "chat-1" not in key_a
    assert "chat-2" not in key_b


def test_unified_call_secrets_includes_auth_header_values():
    target = _direct_target()
    call = _UnifiedToolCall(
        name="search_job_cards",
        arguments={"query": "rack"},
        target=target,
        auth_headers={"Authorization": "Bearer static", "X-Action-Token": "chat-secret"},
    )
    secrets = _unified_call_secrets(call)
    assert "Bearer static" in secrets
    assert "chat-secret" in secrets


# ── executor: execute() direct branch ────────────────────────────────────


@pytest.mark.asyncio
async def test_execute_direct_mcp_strips_args_and_attaches_auth_headers(monkeypatch):
    operation_slug = "dcplaner.search_job_cards"
    target = _direct_target(operation_slug=operation_slug)
    binding = OperationExecutionBinding(
        operation_slug=operation_slug,
        target=target,
        context=OperationRuntimeContext(
            instance_id=str(uuid4()), instance_slug="dcplaner-data",
            provider_instance_id=target.provider_instance_id,
            provider_instance_slug="dcplaner-mcp", has_credentials=True,
            credential_scope="auto", config={}, provider_config={}, domain="api",
            data_instance_url=None, provider_url=target.provider_url,
        ),
        credential=None,
    )
    ctx = ToolContext(tenant_id=uuid4(), user_id=uuid4())
    ctx.set_runtime_deps(RuntimeDependencies(
        operation_executor=DirectOperationExecutor(),
        execution_graph=RuntimeExecutionGraph(bindings={operation_slug: binding}),
        session_factory=_fake_session_factory(),
    ))
    ctx.extra["run_credential_overrides"] = {
        "dcplaner-mcp": OperationCredentialContext(
            auth_type="token",
            payload={"token": "chat-token", "header": "X-Action-Token"},
            credential_id="run:1",
            owner_type="run",
        )
    }
    _patch_credential_service(
        monkeypatch,
        SimpleNamespace(auth_type="bearer", payload={"access_token": "static"},
                        credential_id=uuid4(), owner_type="platform"),
    )

    executor = DirectOperationExecutor()
    captured = {}

    async def _fake_unified(call, ctx):
        captured["call"] = call
        return ToolResult.ok({"ok": True})

    monkeypatch.setattr(executor, "_execute_unified_call", _fake_unified)

    result = await executor.execute(
        ToolCall(
            id="call-1",
            tool_name=operation_slug,
            arguments={"collection_slug": "dcplaner", "query": "rack-12"},
        ),
        ctx,
    )

    assert result.success is True
    call = captured["call"]
    # Platform routing field stripped, public argument preserved.
    assert "collection_slug" not in call.arguments
    assert call.arguments["query"] == "rack-12"
    # Both auth layers attached.
    assert call.auth_headers == {
        "Authorization": "Bearer static",
        "X-Action-Token": "chat-token",
    }


@pytest.mark.asyncio
async def test_execute_direct_mcp_fails_before_dispatch_on_malformed_run_credential(monkeypatch):
    operation_slug = "dcplaner.search_job_cards"
    target = _direct_target(operation_slug=operation_slug)
    binding = OperationExecutionBinding(
        operation_slug=operation_slug,
        target=target,
        context=OperationRuntimeContext(
            instance_id=str(uuid4()), instance_slug="dcplaner-data",
            provider_instance_id=target.provider_instance_id,
            provider_instance_slug="dcplaner-mcp", has_credentials=True,
            credential_scope="auto", config={}, provider_config={}, domain="api",
            data_instance_url=None, provider_url=target.provider_url,
        ),
        credential=None,
    )
    ctx = ToolContext(tenant_id=uuid4(), user_id=uuid4())
    ctx.set_runtime_deps(RuntimeDependencies(
        operation_executor=DirectOperationExecutor(),
        execution_graph=RuntimeExecutionGraph(bindings={operation_slug: binding}),
        session_factory=_fake_session_factory(),
    ))
    ctx.extra["run_credential_overrides"] = {
        "dcplaner-mcp": OperationCredentialContext(
            auth_type="token",
            payload={"token": "secret-value"},  # missing 'header' → ValueError
            credential_id="run:1",
            owner_type="run",
        )
    }
    _patch_credential_service(monkeypatch, None)

    executor = DirectOperationExecutor()
    dispatch = AsyncMock()
    monkeypatch.setattr(executor, "_execute_unified_call", dispatch)

    result = await executor.execute(
        ToolCall(id="call-1", tool_name=operation_slug, arguments={"query": "x"}),
        ctx,
    )

    assert result.success is False
    # No upstream request must be sent when auth headers cannot be built.
    dispatch.assert_not_awaited()
    assert "secret-value" not in str(result)