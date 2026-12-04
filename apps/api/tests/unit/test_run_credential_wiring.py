"""Wiring tests for the A2A run-credential override chain.

Covers the links between the components: the executor forwards
ctx.extra["run_credential_overrides"] into the preflight call, and the
preflight applies them to the operation router before any resolution starts.
The resolver-side behaviour is covered by test_runtime_credential_resolver.py
and the admission/storage side by the DURABLE_RUNTIME_PG integration tests.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.agents.contracts import OperationCredentialContext
from app.agents.context import RuntimeDependencies, ToolContext
from app.agents.execution_preflight import ExecutionPreflight
from app.core.exceptions import AgentUnavailableError
from app.runtime.agent_executor import AgentExecutor


def _overrides() -> dict[str, OperationCredentialContext]:
    return {"external-system": OperationCredentialContext(
        auth_type="bearer",
        payload={"token": "transient"},
        credential_id="run:1",
        owner_type="run",
    )}


def _ctx(extra: dict | None = None) -> ToolContext:
    ctx = ToolContext(user_id=uuid4(), tenant_id=uuid4(), request_id="r", scopes=[], extra=dict(extra or {}))
    # No session factory: _prepare_sub_agent_request then uses the shared
    # preflight instance, which we replace with a recording stub.
    ctx.set_runtime_deps(RuntimeDependencies(session_factory=None))
    return ctx


@pytest.mark.asyncio
async def test_prepare_sub_agent_request_forwards_overrides_to_preflight():
    executor = AgentExecutor(session=AsyncMock(), llm_client=AsyncMock())
    overrides = _overrides()
    prepare = AsyncMock(return_value=SimpleNamespace())
    executor.preflight = SimpleNamespace(prepare=prepare)

    await executor._prepare_sub_agent_request(
        ctx=_ctx({"run_credential_overrides": overrides}),
        agent_slug="data-agent",
        user_id=uuid4(),
        tenant_id=uuid4(),
        request_text="text",
        platform_config=None,
        agent_version_id=None,
        lifecycle_agent_execution_id=None,
        timeout_s=5,
    )

    kwargs = prepare.await_args.kwargs
    assert kwargs["run_credential_overrides"] == overrides


@pytest.mark.asyncio
async def test_prepare_sub_agent_request_without_overrides_sends_none():
    executor = AgentExecutor(session=AsyncMock(), llm_client=AsyncMock())
    prepare = AsyncMock(return_value=SimpleNamespace())
    executor.preflight = SimpleNamespace(prepare=prepare)

    await executor._prepare_sub_agent_request(
        ctx=_ctx(),
        agent_slug="data-agent",
        user_id=uuid4(),
        tenant_id=uuid4(),
        request_text="text",
        platform_config=None,
        agent_version_id=None,
        lifecycle_agent_execution_id=None,
        timeout_s=5,
    )

    assert "run_credential_overrides" not in prepare.await_args.kwargs


@pytest.mark.asyncio
async def test_preflight_applies_overrides_to_router_before_resolution():
    preflight = ExecutionPreflight(AsyncMock())
    overrides = _overrides()
    applied = []
    preflight.operation_router = SimpleNamespace(
        apply_run_credential_overrides=lambda value: applied.append(value),
    )

    async def fail_resolution(**_kwargs):
        # Overrides must be applied before agent resolution starts.
        raise AgentUnavailableError("stop after applying")

    preflight.agent_resolver = SimpleNamespace(resolve=fail_resolution)

    with pytest.raises(AgentUnavailableError):
        await preflight.prepare(
            "data-agent",
            uuid4(),
            uuid4(),
            run_credential_overrides=overrides,
        )

    assert applied == [overrides]
