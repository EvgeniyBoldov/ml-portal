from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.agents.contracts import (
    AvailableActions,
    MissingRequirements,
    ProviderExecutionTarget,
    ResolvedDataInstance,
    ResolvedOperation,
)
from app.agents.execution_preflight import ExecutionPreflight
from app.agents.runtime_graph import (
    OperationExecutionBinding,
    OperationRuntimeContext,
    RuntimeExecutionGraph,
)
from app.core.exceptions import AgentUnavailableError, AppError
from app.services.sandbox_override_resolver import SandboxToolOverrides


def _resolved_instance(*, slug: str, collection_id: str, collection_slug: str) -> ResolvedDataInstance:
    return ResolvedDataInstance(
        instance_id=f"inst-{slug}",
        slug=slug,
        name=slug,
        domain="collection.table",
        collection_id=collection_id,
        collection_slug=collection_slug,
        placement="local",
    )


def _resolved_operation(*, instance_slug: str) -> ResolvedOperation:
    operation_slug = f"instance.{instance_slug}.search"
    target = ProviderExecutionTarget(
        operation_slug=operation_slug,
        provider_type="local",
        data_instance_id=f"inst-{instance_slug}",
        data_instance_slug=instance_slug,
        handler_slug="collection.search",
    )
    return ResolvedOperation(
        operation_slug=operation_slug,
        operation="search",
        name=operation_slug,
        data_instance_id=f"inst-{instance_slug}",
        data_instance_slug=instance_slug,
        source="local",
        target=target,
    )


def _execution_graph(operations: list[ResolvedOperation]) -> RuntimeExecutionGraph:
    bindings = {}
    for operation in operations:
        bindings[operation.operation_slug] = OperationExecutionBinding(
            operation_slug=operation.operation_slug,
            target=operation.target,
            context=OperationRuntimeContext(
                instance_id=operation.data_instance_id,
                instance_slug=operation.data_instance_slug,
                provider_instance_id=operation.data_instance_id,
                provider_instance_slug=operation.data_instance_slug,
                has_credentials=False,
                config={},
                provider_config={},
                domain="collection.table",
            ),
        )
    return RuntimeExecutionGraph(bindings=bindings)


def test_collection_filter_does_not_leak_bindings_through_shared_provider_slug():
    allowed = _resolved_instance(slug="shared", collection_id="allowed-id", collection_slug="allowed")
    denied = _resolved_instance(slug="shared", collection_id="denied-id", collection_slug="denied")
    operations = []
    for slug in ("allowed", "denied", "orphan"):
        op = _resolved_operation(instance_slug="shared")
        op.collection_slug = slug
        op.operation_slug = f"collection.{slug}.search"
        operations.append(op)
    result = SimpleNamespace(resolved_data_instances=[allowed, denied], resolved_operations=operations,
        effective_permissions=None, execution_graph=_execution_graph(operations))
    ExecutionPreflight(session=SimpleNamespace())._apply_collection_filter(
        operation_result=result, agent=SimpleNamespace(allow_all_collections=False,
            allowed_collection_ids=["allowed-id"]), agent_slug="agent", default_collection_allow=True)
    assert [op.collection_slug for op in result.resolved_operations] == ["allowed"]
    assert set(result.execution_graph.bindings) == {"collection.allowed.search"}


def test_collection_filter_removes_orphan_operations_even_when_instances_unchanged():
    allowed = _resolved_instance(slug="shared", collection_id="allowed-id", collection_slug="allowed")
    op = _resolved_operation(instance_slug="shared")
    op.collection_slug = "unbound"
    result = SimpleNamespace(resolved_data_instances=[allowed], resolved_operations=[op],
        effective_permissions=None, execution_graph=_execution_graph([op]))
    ExecutionPreflight(session=SimpleNamespace())._apply_collection_filter(
        operation_result=result, agent=SimpleNamespace(allow_all_collections=True),
        agent_slug="agent", default_collection_allow=True)
    assert result.resolved_operations == []
    assert not result.execution_graph.bindings


@pytest.mark.asyncio
async def test_execution_preflight_forwards_sandbox_tool_overrides_to_operation_router():
    preflight = ExecutionPreflight(session=SimpleNamespace())
    operation_result = SimpleNamespace(resolved_operations=[])
    preflight.operation_router.resolve = AsyncMock(return_value=operation_result)
    overrides = SandboxToolOverrides(
        publication={"discovered-netbox": False},
        semantics={"discovered-netbox": {"title": "NetBox inventory"}},
    )

    await preflight._resolve_operations(
        user_id=uuid4(),
        tenant_id=uuid4(),
        agent_slug="inventory.netbox",
        agent=SimpleNamespace(allow_all_collections=True),
        effective_permissions_override=None,
        default_collection_allow=True,
        sandbox_tool_overrides=overrides,
    )

    assert preflight.operation_router.resolve.await_args.kwargs["sandbox_tool_overrides"] is overrides


def _build_preflight(
    *,
    allowed_collection_ids,
    allow_all_collections=False,
    rbac_allow_fn,
    instances: list[ResolvedDataInstance],
):
    preflight = ExecutionPreflight(session=SimpleNamespace())

    operations = [_resolved_operation(instance_slug=inst.slug) for inst in instances]
    operation_result = SimpleNamespace(
        resolved_operations=operations,
        resolved_data_instances=instances,
        execution_graph=_execution_graph(operations),
        effective_permissions=SimpleNamespace(is_collection_allowed=rbac_allow_fn),
        missing=MissingRequirements(),
    )
    preflight.operation_router = SimpleNamespace(resolve=AsyncMock(return_value=operation_result))
    preflight.agent_resolver = SimpleNamespace(
        resolve=AsyncMock(
            return_value=SimpleNamespace(
                agent=SimpleNamespace(
                    slug="agent-a",
                    allowed_collection_ids=allowed_collection_ids,
                    allow_all_collections=allow_all_collections,
                ),
                agent_version=SimpleNamespace(compiled_prompt="prompt"),
            )
        ),
        available_actions_builder=SimpleNamespace(
            build=AsyncMock(return_value=AvailableActions()),
        ),
    )
    preflight.runtime_rbac_resolver = SimpleNamespace(
        resolve_effective_permissions=AsyncMock(return_value=operation_result.effective_permissions),
        is_agent_allowed=Mock(return_value=True),
        filter_agents_by_slug=Mock(return_value=([], [])),
    )
    preflight.trace_logger = SimpleNamespace(
        trace=SimpleNamespace(log_routing_decision=AsyncMock()),
    )
    return preflight


@pytest.mark.asyncio
async def test_collection_filter_keeps_all_when_agent_allows_any_and_rbac_allows_all():
    c1 = str(uuid4())
    c2 = str(uuid4())
    preflight = _build_preflight(
        allowed_collection_ids=None,
        allow_all_collections=True,
        rbac_allow_fn=lambda _slug: True,
        instances=[
            _resolved_instance(slug="alpha", collection_id=c1, collection_slug="collection.alpha"),
            _resolved_instance(slug="beta", collection_id=c2, collection_slug="collection.beta"),
        ],
    )
    event_sink = SimpleNamespace(emit=AsyncMock())

    result = await preflight.prepare(
        agent_slug="agent-a",
        user_id=uuid4(),
        tenant_id=uuid4(),
        include_routable_agents=False,
        event_sink=event_sink,
        trace_parent_id=str(uuid4()),
    )

    assert {inst.slug for inst in result.resolved_data_instances} == {"alpha", "beta"}
    assert {op.data_instance_slug for op in result.resolved_operations} == {"alpha", "beta"}
    assert set(result.execution_graph.bindings.keys()) == {
        "instance.alpha.search",
        "instance.beta.search",
    }
    rbac_events = [call.args[0] for call in event_sink.emit.await_args_list if call.args[0].type.value == "rbac_snapshot"]
    assert len(rbac_events) == 2
    assert rbac_events[-1].data["rbac"]["collection_filter"]["allowed"] == ["collection.alpha", "collection.beta"]


@pytest.mark.asyncio
async def test_collection_filter_ignores_explicit_bindings_when_allow_all_enabled():
    c1 = str(uuid4())
    c2 = str(uuid4())
    preflight = _build_preflight(
        allowed_collection_ids=[c1],
        allow_all_collections=True,
        rbac_allow_fn=lambda _slug: True,
        instances=[
            _resolved_instance(slug="alpha", collection_id=c1, collection_slug="collection.alpha"),
            _resolved_instance(slug="beta", collection_id=c2, collection_slug="collection.beta"),
        ],
    )

    result = await preflight.prepare(
        agent_slug="agent-a",
        user_id=uuid4(),
        tenant_id=uuid4(),
        include_routable_agents=False,
    )

    assert {inst.slug for inst in result.resolved_data_instances} == {"alpha", "beta"}
    assert {op.data_instance_slug for op in result.resolved_operations} == {"alpha", "beta"}
    assert set(result.execution_graph.bindings.keys()) == {
        "instance.alpha.search",
        "instance.beta.search",
    }


@pytest.mark.asyncio
async def test_collection_filter_applies_agent_allowed_collection_ids():
    c1 = str(uuid4())
    c2 = str(uuid4())
    preflight = _build_preflight(
        allowed_collection_ids=[c1],
        rbac_allow_fn=lambda _slug: True,
        instances=[
            _resolved_instance(slug="alpha", collection_id=c1, collection_slug="collection.alpha"),
            _resolved_instance(slug="beta", collection_id=c2, collection_slug="collection.beta"),
        ],
    )

    result = await preflight.prepare(
        agent_slug="agent-a",
        user_id=uuid4(),
        tenant_id=uuid4(),
        include_routable_agents=False,
    )

    assert [inst.slug for inst in result.resolved_data_instances] == ["alpha"]
    assert [op.data_instance_slug for op in result.resolved_operations] == ["alpha"]
    assert set(result.execution_graph.bindings.keys()) == {"instance.alpha.search"}
    assert preflight.operation_router.resolve.await_args.kwargs["collection_ids"] == {c1}


@pytest.mark.asyncio
async def test_collection_filter_applies_rbac_denied_slug():
    c1 = str(uuid4())
    c2 = str(uuid4())
    preflight = _build_preflight(
        allowed_collection_ids=None,
        allow_all_collections=True,
        rbac_allow_fn=lambda slug: slug != "collection.beta",
        instances=[
            _resolved_instance(slug="alpha", collection_id=c1, collection_slug="collection.alpha"),
            _resolved_instance(slug="beta", collection_id=c2, collection_slug="collection.beta"),
        ],
    )

    result = await preflight.prepare(
        agent_slug="agent-a",
        user_id=uuid4(),
        tenant_id=uuid4(),
        include_routable_agents=False,
    )

    assert [inst.slug for inst in result.resolved_data_instances] == ["alpha"]
    assert [op.data_instance_slug for op in result.resolved_operations] == ["alpha"]
    assert set(result.execution_graph.bindings.keys()) == {"instance.alpha.search"}


@pytest.mark.asyncio
async def test_collection_filter_denies_all_when_agent_has_no_bindings_and_allow_all_disabled():
    c1 = str(uuid4())
    preflight = _build_preflight(
        allowed_collection_ids=None,
        allow_all_collections=False,
        rbac_allow_fn=lambda _slug: True,
        instances=[
            _resolved_instance(slug="alpha", collection_id=c1, collection_slug="collection.alpha"),
        ],
    )

    result = await preflight.prepare(
        agent_slug="agent-a",
        user_id=uuid4(),
        tenant_id=uuid4(),
        include_routable_agents=False,
    )

    assert result.resolved_data_instances == []
    assert result.resolved_operations == []
    assert result.execution_graph.bindings == {}
    assert preflight.operation_router.resolve.await_args.kwargs["collection_ids"] == set()


@pytest.mark.asyncio
async def test_collection_filter_intersects_agent_allowlist_and_rbac():
    c1 = str(uuid4())
    c2 = str(uuid4())
    preflight = _build_preflight(
        allowed_collection_ids=[c1, c2],
        rbac_allow_fn=lambda slug: slug != "collection.beta",
        instances=[
            _resolved_instance(slug="alpha", collection_id=c1, collection_slug="collection.alpha"),
            _resolved_instance(slug="beta", collection_id=c2, collection_slug="collection.beta"),
        ],
    )

    result = await preflight.prepare(
        agent_slug="agent-a",
        user_id=uuid4(),
        tenant_id=uuid4(),
        include_routable_agents=False,
    )

    assert [inst.slug for inst in result.resolved_data_instances] == ["alpha"]
    assert [op.data_instance_slug for op in result.resolved_operations] == ["alpha"]
    assert set(result.execution_graph.bindings.keys()) == {"instance.alpha.search"}


@pytest.mark.asyncio
async def test_preflight_passes_version_and_checks_rbac_for_resolved_agent():
    collection_id = str(uuid4())
    preflight = _build_preflight(
        allowed_collection_ids=None,
        rbac_allow_fn=lambda _slug: True,
        instances=[
            _resolved_instance(
                slug="alpha",
                collection_id=collection_id,
                collection_slug="collection.alpha",
            ),
        ],
    )
    version_id = uuid4()

    await preflight.prepare(
        agent_slug="Agent-A",
        user_id=uuid4(),
        tenant_id=uuid4(),
        include_routable_agents=False,
        agent_version_id=version_id,
    )

    preflight.agent_resolver.resolve.assert_awaited_once()
    assert preflight.agent_resolver.resolve.await_args.kwargs["agent_version_id"] == version_id
    assert preflight.agent_resolver.resolve.await_args.kwargs["agent_slug"] == "Agent-A"
    assert preflight.runtime_rbac_resolver.is_agent_allowed.call_args.kwargs["agent_slug"] == "agent-a"


@pytest.mark.asyncio
async def test_preflight_blocks_agent_invocation_when_rbac_denies_agent():
    collection_id = str(uuid4())
    preflight = _build_preflight(
        allowed_collection_ids=[collection_id],
        rbac_allow_fn=lambda _slug: True,
        instances=[_resolved_instance(slug="alpha", collection_id=collection_id, collection_slug="collection.alpha")],
    )
    preflight.runtime_rbac_resolver.is_agent_allowed.return_value = False
    event_sink = SimpleNamespace(emit=AsyncMock())
    agent_execution_id = str(uuid4())

    with pytest.raises(AgentUnavailableError) as error:
        await preflight.prepare(
            agent_slug="agent-a",
            user_id=uuid4(),
            tenant_id=uuid4(),
            include_routable_agents=False,
            event_sink=event_sink,
            trace_parent_id=agent_execution_id,
        )

    assert error.value.reason_code == "rbac_agent_invoke_denied"
    preflight.operation_router.resolve.assert_not_awaited()
    rbac_events = [call.args[0] for call in event_sink.emit.await_args_list if call.args[0].type.value == "rbac_snapshot"]
    assert len(rbac_events) == 1
    assert rbac_events[0].data["entity_id"] == agent_execution_id
    assert rbac_events[0].data["rbac"]["agent_access"]["allowed"] is False


@pytest.mark.asyncio
async def test_preflight_logs_agent_rbac_before_operation_resolution_fails():
    preflight = _build_preflight(
        allowed_collection_ids=None,
        allow_all_collections=True,
        rbac_allow_fn=lambda _slug: True,
        instances=[],
    )
    preflight.operation_router.resolve.side_effect = RuntimeError("credentials unavailable")
    event_sink = SimpleNamespace(emit=AsyncMock())
    agent_execution_id = str(uuid4())

    with pytest.raises(AppError, match="credentials unavailable"):
        await preflight.prepare(
            agent_slug="agent-a", user_id=uuid4(), tenant_id=uuid4(),
            include_routable_agents=False, event_sink=event_sink,
            trace_parent_id=agent_execution_id,
        )

    rbac_events = [call.args[0] for call in event_sink.emit.await_args_list if call.args[0].type.value == "rbac_snapshot"]
    assert len(rbac_events) == 1
    assert rbac_events[0].data["entity_id"] == agent_execution_id
    assert rbac_events[0].data["rbac"]["agent_access"]["allowed"] is True


@pytest.mark.asyncio
async def test_llm_only_preflight_skips_discovery_but_checks_agent_rbac():
    preflight = _build_preflight(
        allowed_collection_ids=None, allow_all_collections=True,
        rbac_allow_fn=lambda _slug: True, instances=[],
    )
    request = await preflight.prepare(
        agent_slug="agent-a", user_id=uuid4(), tenant_id=uuid4(),
        include_routable_agents=False, enable_operations=False,
    )
    preflight.operation_router.resolve.assert_not_awaited()
    preflight.runtime_rbac_resolver.is_agent_allowed.assert_called_once()
    assert request.resolved_operations == []
    assert request.resolved_data_instances == []

    preflight.runtime_rbac_resolver.is_agent_allowed.return_value = False
    with pytest.raises(AgentUnavailableError):
        await preflight.prepare(
            agent_slug="agent-a", user_id=uuid4(), tenant_id=uuid4(),
            include_routable_agents=False, enable_operations=False,
        )
    preflight.operation_router.resolve.assert_not_awaited()
