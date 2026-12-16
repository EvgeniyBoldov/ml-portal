from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, create_autospec
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.agents.context import ToolContext
from app.agents.execution_preflight import ExecutionPreflight
from app.core.exceptions import ConflictError, ExternalServiceError, ForbiddenError
from app.models.agent import AgentType
from app.runtime.agent_executor import AgentExecutor
from app.runtime.orchestrator_contracts import TaskCompletionDeclaration, TaskExecutionError, TaskExecutionReceipt, TaskRequest
from app.schemas.agents import AgentCreate, AgentUpdate
from app.schemas.shadow_agents import ShadowAgentRequest, ShadowAgentResponse
from app.services import shadow_agent_service as module
from app.services.permission_service import EffectivePermissions
from app.services.runtime_event_logger import RuntimeEventLogger


@pytest.mark.parametrize("payload", [
    {"agent": "a"}, {"data": {}}, {"agent": "", "data": {}},
    {"agent": 1, "data": {}}, {"agent": "a", "data": []},
    {"agent": "a", "data": {}, "user_id": "forged"},
    {"agent": "a", "data": {"invalid": float("nan")}},
])
def test_request_rejects_invalid_envelopes(payload):
    with pytest.raises(ValidationError):
        ShadowAgentRequest.model_validate(payload)


def test_agent_type_defaults_and_validation():
    assert AgentCreate(slug="a", name="A").agent_type == AgentType.REGULAR
    assert AgentCreate(slug="a", name="A", agent_type="shadow").agent_type == AgentType.SHADOW
    assert AgentUpdate(agent_type="regular").agent_type == AgentType.REGULAR
    with pytest.raises(ValidationError):
        AgentCreate(slug="a", name="A", agent_type="other")
    assert AgentUpdate(launch_modes=["runtime", "a2a"]).launch_modes == {"runtime", "a2a"}
    with pytest.raises(ValidationError):
        AgentUpdate(launch_modes=[])


@pytest.fixture
def invocation(monkeypatch):
    agent = SimpleNamespace(slug="shadow-a", agent_type="shadow", logging_level="full")
    version = SimpleNamespace(id=uuid4(), version=3, status="published", requires_fresh_retrieval=False,
                              mission="Summarize the supplied text.")
    agents = SimpleNamespace(get_agent_by_slug=AsyncMock(return_value=agent),
                             resolve_published_version=AsyncMock(return_value=version))
    permissions = SimpleNamespace(resolve_permissions=AsyncMock(
        return_value=EffectivePermissions(agent_permissions={agent.slug: True})))
    monkeypatch.setattr(module, "AgentService", lambda _: agents)
    monkeypatch.setattr(module, "PermissionService", lambda _: permissions)
    monkeypatch.setattr(module, "RuntimeConfigService", lambda _: SimpleNamespace(get_pipeline_config=AsyncMock(return_value={})))
    journal = create_autospec(RuntimeEventLogger, instance=True)
    journal.for_entity.return_value = journal
    monkeypatch.setattr(module.RuntimeEventJournalFactory, "create", Mock(return_value=journal))
    monkeypatch.setattr(module, "get_session_factory", lambda: None)
    from app.runtime.memory.effective_scope import EffectiveScopeContext
    scope_service = SimpleNamespace(validate_keys=AsyncMock(side_effect=lambda keys: keys),
        resolve_context=AsyncMock(return_value=EffectiveScopeContext()))
    monkeypatch.setattr(module, "MemoryScopePreferencesService", lambda _: scope_service)
    monkeypatch.setattr(module, "ShadowExecutionGuardService", lambda *args, **kwargs: SimpleNamespace(
        start=AsyncMock(), finish=AsyncMock()))
    service = module.ShadowAgentService(AsyncMock(), AsyncMock())
    service.executor.execute_attempt = AsyncMock(return_value=TaskExecutionReceipt(
        declaration=TaskCompletionDeclaration(completion="fulfilled", structured_response={"value": 42})))
    user_id, tenant_id = uuid4(), uuid4()
    return SimpleNamespace(service=service, agent=agent, version=version, permissions=permissions, scope_service=scope_service,
                           journal=journal, user_id=user_id, tenant_id=tenant_id,
                           kwargs=dict(user_id=user_id, tenant_id=tenant_id, scopes=["invoke"], request_id="test-request"))


async def invoke(fixture):
    return await fixture.service.invoke(ShadowAgentRequest(agent="shadow-a", data={"text": "x" * 9000}), **fixture.kwargs)


@pytest.mark.asyncio
async def test_invocation_preserves_identity_and_isolates_context(invocation):
    result = await invoke(invocation)
    assert result.model_dump() == {"agent": "shadow-a", "result": {"value": 42}}
    kwargs = invocation.service.executor.execute_attempt.call_args.kwargs
    assert kwargs["user_id"] == invocation.user_id
    assert kwargs["tenant_id"] == invocation.tenant_id
    assert kwargs["agent_version_id"] == invocation.version.id
    assert kwargs["messages"] == []
    assert kwargs["ctx"].chat_id is None
    assert kwargs["ctx"].extra["shadow_execution"] is True
    assert kwargs["ctx"].scopes == ["invoke"]
    assert kwargs["request"].inputs == {"text": "x" * 9000}
    assert kwargs["request"].memory_context == []
    invocation.permissions.resolve_permissions.assert_awaited_once_with(
        user_id=invocation.user_id, tenant_id=invocation.tenant_id)
    events = [call.args[0] for call in invocation.journal.emit.await_args_list]
    assert events[-1].data["status"] == "completed"
    assert events[-2].data["status"] == "completed"


@pytest.mark.asyncio
async def test_rbac_denial_prevents_execution(invocation):
    invocation.permissions.resolve_permissions.return_value = EffectivePermissions()
    with pytest.raises(ForbiddenError):
        await invoke(invocation)
    invocation.service.executor.execute_attempt.assert_not_awaited()


@pytest.mark.asyncio
async def test_a2a_invocation_stamps_journal_identity(invocation):
    invocation.agent.execution_modes = ["a2a"]
    invocation_id = uuid4()
    await invocation.service.invoke(
        ShadowAgentRequest(agent="shadow-a", data={"key": 42}),
        a2a=True, invocation_id=invocation_id,
        a2a_context={
            "task_id": "task-9", "conversation_id": "conv-9",
            "user": {"mail": "person@example.org", "name": "Person"},
            "reply_to": {"key": "clouds:express"},
        },
        **invocation.kwargs,
    )
    # The journal run is the durable invocation identity.
    context = module.RuntimeEventJournalFactory.create.call_args.kwargs["context"]
    assert context.run_id == invocation_id
    events = [call.args[0] for call in invocation.journal.emit.await_args_list]
    run_start = next(event for event in events if event.type.value == "run_start")
    agent_start = next(event for event in events if event.type.value == "agent_start")
    for event in (run_start, agent_start):
        assert event.data["launch_source"] == "a2a"
        assert event.data["a2a_task_id"] == "task-9"
        assert event.data["a2a_conversation_id"] == "conv-9"
    assert agent_start.data["invocation_id"] == str(invocation_id)
    # The initiator envelope never enters the runtime journal.
    assert all("user" not in event.data and "reply_to" not in event.data
               for event in events if event.type.value in {"run_start", "agent_start"})


@pytest.mark.asyncio
async def test_a2a_checks_launch_mode_and_permissions_for_regular_agent(invocation):
    invocation.agent.agent_type = "regular"
    payload = ShadowAgentRequest(agent="shadow-a", data={"key": 42})
    with pytest.raises(ForbiddenError):
        await invocation.service.invoke(payload, a2a=True, **invocation.kwargs)

    invocation.agent.execution_modes = ["runtime", "a2a"]
    invocation.permissions.resolve_permissions.return_value = EffectivePermissions()
    with pytest.raises(ForbiddenError):
        await invocation.service.invoke(payload, a2a=True, **invocation.kwargs)
    invocation.service.executor.execute_attempt.assert_not_awaited()

    invocation.permissions.resolve_permissions.return_value = EffectivePermissions(
        agent_permissions={invocation.agent.slug: True},
    )
    result = await invocation.service.invoke(payload, a2a=True, **invocation.kwargs)
    assert result.result == {"value": 42}
    with pytest.raises(ConflictError):
        await invocation.service.invoke(payload, **invocation.kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("agent_type", "regular"), ("status", "draft")])
async def test_incompatible_agent_is_rejected(invocation, field, value):
    setattr(invocation.agent if field == "agent_type" else invocation.version, field, value)
    with pytest.raises(ConflictError):
        await invoke(invocation)
    invocation.service.executor.execute_attempt.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [{"bad": float("inf")}])
async def test_invalid_results_fail_run(invocation, result):
    invocation.service.executor.execute_attempt.return_value = TaskExecutionReceipt(
        declaration=TaskCompletionDeclaration(completion="fulfilled", structured_response=result))
    with pytest.raises(ExternalServiceError):
        await invoke(invocation)
    events = [call.args[0] for call in invocation.journal.emit.await_args_list]
    assert events[-2].data["status"] == "failed"
    assert events[-1].data["status"] == "failed"


@pytest.mark.asyncio
async def test_runtime_failure_maps_to_upstream_error(invocation):
    invocation.service.executor.execute_attempt.side_effect = TaskExecutionError(
        code="agent_failed", message="failed", retryable=False)
    with pytest.raises(ExternalServiceError):
        await invoke(invocation)


@pytest.mark.asyncio
async def test_direct_a2a_stops_when_confirmation_is_required(invocation):
    from app.runtime.orchestrator_contracts import TaskConfirmationRequired

    invocation.agent.execution_modes = ["a2a"]
    invocation.service.executor.execute_attempt.side_effect = TaskConfirmationRequired({"summary": "Create Jira issue"})

    with pytest.raises(ExternalServiceError) as error:
        await invocation.service.invoke(ShadowAgentRequest(agent="shadow-a", data={}), a2a=True, **invocation.kwargs)

    assert error.value.details == {"error_code": "confirmation_not_allowed", "retryable": False}
    assert "требует подтверждения" in str(error.value)


@pytest.mark.asyncio
async def test_shadow_keeps_provider_reason_in_trace_and_safe_public_explanation(invocation):
    invocation.service.executor.execute_attempt.side_effect = TaskExecutionError(
        code="llm_invalid_request", message="Agent LLM call failed", retryable=False,
        details={"status_code": 400, "provider_message": "oneOf is forbidden",
                 "provider_param": "response_format", "user_message": "LLM rejected the request"},
    )
    with pytest.raises(ExternalServiceError) as raised:
        await invoke(invocation)
    assert str(raised.value) == "LLM rejected the request"
    assert raised.value.details == {"error_code": "llm_invalid_request", "retryable": False}
    errors = [call.args[0] for call in invocation.journal.emit.await_args_list
              if call.args[0].type.value == "error"]
    assert errors[-1].data["provider_message"] == "oneOf is forbidden"
    assert errors[-1].data["provider_param"] == "response_format"
    assert errors[-1].data["status_code"] == 400


@pytest.mark.asyncio
async def test_cancellation_finishes_run(invocation):
    invocation.service.executor.execute_attempt.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await invoke(invocation)
    assert invocation.journal.emit.await_args_list[-1].args[0].data["status"] == "cancelled"


@pytest.mark.asyncio
async def test_shadow_keeps_large_input_inline():
    task = TaskRequest(task_id="a", executor="shadow-a", intent="invoke", instructions="Do it", inputs={"text": "x" * 9000})
    ctx = ToolContext(user_id=uuid4(), tenant_id=uuid4(), extra={"shadow_execution": True, "runtime_root_run_id": str(uuid4())})
    assert await AgentExecutor._prepare_task_context(task, ctx, str(uuid4())) is task


@pytest.mark.asyncio
async def test_shadow_executor_enables_operation_discovery():
    executor = AgentExecutor(session=AsyncMock(), llm_client=AsyncMock())
    executor.preflight.prepare = AsyncMock(return_value=object())
    ctx = ToolContext(user_id=uuid4(), tenant_id=uuid4(), extra={"shadow_execution": True})
    await executor._prepare_sub_agent_request(
        ctx=ctx, agent_slug="shadow-a", user_id=ctx.user_id, tenant_id=ctx.tenant_id,
        request_text="invoke", platform_config={}, agent_version_id=None,
        lifecycle_agent_execution_id=None, timeout_s=10)
    assert executor.preflight.prepare.call_args.kwargs.get("enable_operations", True) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", [False, True, "exhausted", "interaction"])
async def test_full_executor_runs_one_llm_call_and_returns_json(invocation, monkeypatch, repair):
    """Exercise real executor + agent runtime, replacing only IO boundaries."""
    from app.agents.execution_preflight import ExecutionRequest
    from app.agents.runtime.policy import GenerationParams, PolicyLimits
    from app.services.runtime_event_logger import RuntimeEventLogger, RuntimeLogContext, RuntimeLoggingLevel

    observed = []

    async def emit(self, event, *, phase):
        observed.append(event)
        return event

    monkeypatch.setattr(RuntimeEventLogger, "emit", emit)
    monkeypatch.setattr(
        "app.runtime.datastore_context.load_result_catalog",
        AsyncMock(return_value=([], "available")),
    )
    journal = RuntimeEventLogger(context=RuntimeLogContext(
        run_id=uuid4(), level=RuntimeLoggingLevel.FULL, origin="shadow"))
    monkeypatch.setattr(module.RuntimeEventJournalFactory, "create", Mock(return_value=journal))
    invocation.service.session.scalar.return_value = "full"
    client = SimpleNamespace(chat=AsyncMock(return_value={"choices": [{"message": {"content":
        '{"completion":"fulfilled","structured_response":{"summary":"ok"},"needs":[]}'}}]}))
    if repair is True:
        client.chat.side_effect = [
            {"choices": [{"message": {"content": '{"completion":"fulfilled","interaction":null}'}}]},
            client.chat.return_value,
        ]
    if repair == "exhausted":
        client.chat.side_effect = None
        client.chat.return_value = {"choices": [{"message": {"content": '{"completion":"fulfilled"}'}}]}
    executor = AgentExecutor(session=invocation.service.session, llm_client=client)
    invocation.service.executor = executor
    invocation.version.compiled_prompt = "Summarize the supplied text."
    executor.preflight.prepare = AsyncMock(return_value=ExecutionRequest(
        run_id=uuid4(), agent_slug=invocation.agent.slug, agent=invocation.agent,
        agent_version=invocation.version, user_id=invocation.user_id,
        tenant_id=invocation.tenant_id, prompt=invocation.version.compiled_prompt))
    executor._tool_runtime.config_resolver.resolve = AsyncMock(return_value=(
        PolicyLimits(), GenerationParams(model="test"), {}, SimpleNamespace(sources={})))

    if repair == "interaction":
        from dataclasses import replace
        from app.runtime.interaction import InteractionRequired
        from app.services.durable_runtime_service import DurableRuntimeClaim

        invocation.agent.execution_modes = ["a2a"]
        question = '{"completion":"interaction","structured_response":null,"needs":[],"interaction":{"question":"Which project?","response_type":"text"}}'
        client.chat.side_effect = [{"choices": [{"message": {"content": question}}]}, client.chat.return_value]
        claim = DurableRuntimeClaim(uuid4(), uuid4(), uuid4(), uuid4(), 1, "accepted", None)
        direct = module.DirectA2AExecution(claim=claim, chat_id=uuid4())
        request = ShadowAgentRequest(agent="shadow-a", data={"text": "Create a report"})
        with pytest.raises(InteractionRequired) as paused:
            await invocation.service.invoke(request, a2a=True, direct=direct, **invocation.kwargs)
        interaction = paused.value.interaction
        assert interaction.requester.task_id == str(claim.run_id)
        assert interaction.checkpoint["agent_version_id"] == str(invocation.version.id)
        assert interaction.question == "Which project?"
        resumed = replace(direct, checkpoint=interaction.checkpoint, answers=[{
            "id": interaction.id, "question": interaction.question, "response": "Project Alpha",
        }])
        result = await invocation.service.invoke(request, a2a=True, direct=resumed, **invocation.kwargs)
        assert result.result == {"summary": "ok"}
        assert any("Project Alpha" in message.get("content", "")
                   for message in client.chat.call_args.kwargs["messages"])
        return

    if repair == "exhausted":
        with pytest.raises(ExternalServiceError):
            await invoke(invocation)
        assert any(event.type.value == "error" and event.data.get("error_code") == "output_contract_invalid"
                   for event in observed)
        assert observed[-1].type.value == "run_end"
        assert observed[-1].data["status"] == "failed"
        return
    result = await invoke(invocation)
    assert result.model_dump() == {"agent": "shadow-a", "result": {"summary": "ok"}}
    assert client.chat.await_count == (2 if repair else 1)
    kwargs = client.chat.call_args.kwargs
    assert "response_format" not in kwargs["params"]
    assert any("result.read" in message.get("content", "") for message in kwargs["messages"])
    assert any("x" * 9000 in message.get("content", "") for message in kwargs["messages"])
    assert executor.preflight.prepare.call_args.kwargs.get("enable_operations", True) is True
    assert sum(event.type.value == "agent_start" for event in observed) == 1
    endings = [event for event in observed if event.type.value == "agent_end"]
    assert len(endings) == 1
    assert endings[0].data["status"] == "completed"
    assert observed[-1].type.value == "run_end"


@pytest.mark.asyncio
async def test_explicit_shadow_selection_cannot_bypass_planner_catalog(monkeypatch):
    from app.core.exceptions import AgentUnavailableError
    from app.runtime import pipeline as module
    from app.runtime.platform_config import PlatformSnapshot

    service = SimpleNamespace(get_agent_by_slug=AsyncMock(return_value=SimpleNamespace(agent_type="shadow")))
    monkeypatch.setattr(module, "AgentService", lambda _: service)
    pipeline = module.RuntimePipeline(session=AsyncMock(), llm_client=AsyncMock())
    with pytest.raises(AgentUnavailableError, match="does not allow runtime invocation"):
        await pipeline._resolve_available_agents_for_planner(
            platform=PlatformSnapshot(), explicit_slug="shadow-a", user_id=uuid4(), tenant_id=uuid4())


@pytest.mark.parametrize("result", [None, [], "text", 0, False, {"key": "value"}])
def test_shadow_terminal_preserves_json_values(result):
    import json
    task = TaskRequest(task_id="t", executor="shadow", intent="invoke", instructions="Do it")
    raw = json.dumps({"completion": "fulfilled", "structured_response": result})
    assert AgentExecutor._terminal_validation_errors(raw, task=task, verified={}, shadow=True) == []
    assert AgentExecutor._terminal_validation_errors('{"completion":"fulfilled"}', task=task, verified={}, shadow=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [None, [], "text", 0, False, {"key": "value"}])
async def test_shadow_service_preserves_json_values(invocation, result):
    invocation.version.requires_fresh_retrieval = True
    invocation.service.executor.execute_attempt.return_value = TaskExecutionReceipt(
        declaration=TaskCompletionDeclaration(completion="fulfilled", structured_response=result))
    response = await invoke(invocation)
    assert response.result == result
    assert type(response.result) is type(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(("a2a", "structured", "answer", "expected"), [
    (True, None, "  Ready\n", "  Ready\n"),
    (True, None, "  \n", None),
    (True, None, None, None),
    (True, False, "Ready", False),
    (True, 0, "Ready", 0),
    (True, [], "Ready", []),
    (True, {}, "Ready", {}),
    (False, None, "Ready", None),
])
async def test_invocation_selects_a2a_result(invocation, a2a, structured, answer, expected):
    invocation.service.executor.execute_attempt.return_value = TaskExecutionReceipt(
        declaration=TaskCompletionDeclaration(
            completion="fulfilled", structured_response=structured, answer=answer,
        ),
    )
    response = await invocation.service.invoke(
        ShadowAgentRequest(agent="shadow-a", data={}), a2a=a2a, **invocation.kwargs,
    )
    assert response.result == expected
    assert type(response.result) is type(expected)
    end = next(call.args[0] for call in invocation.journal.emit.await_args_list
               if call.args[0].type.value == "agent_end")
    assert end.data["result"]["structured_response"] == structured
    if a2a:
        assert end.data["result"]["answer"] == answer
        assert end.data["result"]["a2a_result"] == expected
    else:
        assert "a2a_result" not in end.data["result"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_event", ["error", "agent_end", "run_end"])
async def test_shadow_journal_failure_preserves_original_error_and_attempts_run_end(invocation, failed_event):
    original = TaskExecutionError(code="original_failure", message="original", retryable=False)
    invocation.service.executor.execute_attempt.side_effect = original
    async def emit(event, **kwargs):
        if event.type.value == failed_event:
            raise RuntimeError("journal unavailable")
    invocation.journal.emit.side_effect = emit
    with pytest.raises(ExternalServiceError) as caught:
        await invoke(invocation)
    assert caught.value.__cause__ is original
    events = [call.args[0].type.value for call in invocation.journal.emit.await_args_list]
    assert events.count("agent_start") == 1
    assert events[-1] == "run_end"


def test_shadow_provider_branches_require_result_even_when_compiled_independently():
    from jsonschema import Draft202012Validator
    from app.runtime.orchestrator_contracts import task_completion_json_schema
    task = TaskRequest(task_id="t", executor="shadow", intent="invoke", instructions="Classify")
    schema = task_completion_json_schema(task, shadow=True, provider_compatible=True)
    for branch in schema["oneOf"]:
        standalone = {**branch, "$defs": schema["$defs"]}
        assert "structured_response" in branch["required"]
        assert not Draft202012Validator(standalone).is_valid({"completion": "fulfilled", "interaction": None})
    Draft202012Validator(schema).validate({"completion": "fulfilled", "structured_response": {"class": "легкий"}})


@pytest.mark.asyncio
async def test_shadow_runs_memory_tool_and_passes_passages_to_next_decision(invocation, monkeypatch):
    """Use the real executor/operation loop; replace only transport and tool IO."""
    import json
    from app.agents.context import ToolResult
    from app.agents.contracts import ProviderExecutionTarget, ResolvedOperation
    from app.agents.execution_preflight import ExecutionRequest
    from app.agents.runtime.policy import GenerationParams, PolicyLimits
    from app.services.runtime_event_logger import RuntimeLogContext, RuntimeLoggingLevel

    monkeypatch.setattr("app.runtime.datastore_context.load_result_catalog", AsyncMock(return_value=([], "available")))
    monkeypatch.setattr(RuntimeEventLogger, "emit", AsyncMock())
    journal = RuntimeEventLogger(context=RuntimeLogContext(run_id=uuid4(), level=RuntimeLoggingLevel.FULL, origin="shadow"))
    monkeypatch.setattr(module.RuntimeEventJournalFactory, "create", Mock(return_value=journal))
    invocation.service.session.scalar.return_value = "full"
    invocation.version.compiled_prompt = "Read memory and return the document title."
    source = {"document_id": str(uuid4()), "document_title": "Operating rules"}
    passage = {"kind": "document_passage", "scope_slug": "company", "text": "Back up before changes.",
               "source_references": [source]}
    client = SimpleNamespace(chat=AsyncMock(side_effect=[
        {"choices": [{"message": {"content": None, "tool_calls": [{"id": "search-1", "type": "function",
            "function": {"name": "memory.search", "arguments": json.dumps({"query": "backup"})}}]}}]},
        {"choices": [{"message": {"content": json.dumps({"completion": "fulfilled",
            "structured_response": {"title": "Operating rules"}, "needs": []})}}]},
    ]))
    executor = AgentExecutor(session=invocation.service.session, llm_client=client)
    invocation.service.executor = executor
    operation = ResolvedOperation(operation_slug="memory.search", operation="memory.search", name="Memory", source="local",
        scope="system", data_instance_id="system", data_instance_slug="system",
        target=ProviderExecutionTarget(operation_slug="memory.search", provider_type="local", handler_slug="memory.search",
                                      data_instance_id="system", data_instance_slug="system"))
    executor.preflight.prepare = AsyncMock(return_value=ExecutionRequest(
        run_id=uuid4(), agent_slug=invocation.agent.slug, agent=invocation.agent, agent_version=invocation.version,
        user_id=invocation.user_id, tenant_id=invocation.tenant_id, prompt=invocation.version.compiled_prompt,
        resolved_operations=[operation]))
    executor._tool_runtime.config_resolver.resolve = AsyncMock(return_value=(
        PolicyLimits(), GenerationParams(model="test"), {"native_tool_calling": True}, SimpleNamespace(sources={})))
    executor._tool_runtime.tools.execute = AsyncMock(return_value=(ToolResult.ok({"groups": [
        {"scope_slug": "company", "success": True, "status": "completed", "items": [passage]}]}, delivery="direct"), [source]))
    result = await invoke(invocation)
    assert result.result == {"title": "Operating rules"}
    assert client.chat.await_count == 2
    executor._tool_runtime.tools.execute.assert_awaited_once()
    second = client.chat.await_args_list[1].kwargs
    assert "response_format" not in second["params"]
    memory_messages = [message["content"] for message in second["messages"]
                       if (message.get("content") or "").startswith("[Document memory for this task]")]
    assert len(memory_messages) == 1
    assert "Back up before changes." in memory_messages[0]
    assert source["document_id"] in memory_messages[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", [None, [], ["company"]])
async def test_shadow_resolves_memory_selection_without_confusing_auth_scopes(invocation, selection):
    from app.runtime.memory.effective_scope import EffectiveScopeContext, ScopeIdentity
    keys = ["company"] if selection is None else selection
    invocation.scope_service.resolve_context.return_value = EffectiveScopeContext(
        selected=[ScopeIdentity(key=key) for key in keys])
    await invocation.service.invoke(ShadowAgentRequest(agent="shadow-a", data={}, scope_keys=selection), **invocation.kwargs)
    context = invocation.scope_service.resolve_context.await_args.kwargs["chat_context"]
    if selection is None:
        assert context == {}
        invocation.scope_service.validate_keys.assert_not_awaited()
    else:
        assert context == {"focus": {"scope_mode": "replace", "scope_keys": selection}}
    kwargs = invocation.service.executor.execute_attempt.await_args.kwargs
    assert kwargs["ctx"].extra["memory_search_scope_keys"] == keys
    assert kwargs["ctx"].scopes == ["invoke"]
    assert kwargs["request"].scope_context["keys"] == keys


@pytest.mark.asyncio
async def test_unknown_scope_prevents_shadow_execution(invocation):
    from app.core.exceptions import ValidationError as AppValidationError
    invocation.scope_service.validate_keys.side_effect = ValueError("Unknown memory scope")
    with pytest.raises(AppValidationError):
        await invocation.service.invoke(ShadowAgentRequest(agent="shadow-a", data={}, scope_keys=["unknown"]), **invocation.kwargs)
    invocation.service.executor.execute_attempt.assert_not_awaited()


def test_async_idempotency_distinguishes_memory_selection():
    from app.services.shadow_invocation_service import ShadowInvocationService
    fingerprint = ShadowInvocationService.request_fingerprint
    base = dict(agent="shadow-a", data={})
    assert fingerprint(ShadowAgentRequest(**base)) == fingerprint(ShadowAgentRequest(**base, scope_keys=None))
    assert fingerprint(ShadowAgentRequest(**base)) != fingerprint(ShadowAgentRequest(**base, scope_keys=[]))
    assert fingerprint(ShadowAgentRequest(**base, scope_keys=[])) != fingerprint(ShadowAgentRequest(**base, scope_keys=["company"]))


@pytest.mark.asyncio
async def test_a2a_invocation_loads_run_credential_overrides_into_context(invocation, monkeypatch):
    """The a2a admission key resolves the stored run credentials into the
    execution context; the runtime picks them up as per-run overrides."""
    from app.agents.contracts import OperationCredentialContext

    overrides = {"external-system": OperationCredentialContext(
        auth_type="bearer", payload={"token": "transient"}, credential_id="run:1", owner_type="run",
    )}
    load = AsyncMock(return_value=overrides)
    monkeypatch.setattr(module, "RunCredentialService", lambda session: SimpleNamespace(load_overrides=load))
    invocation.agent.execution_modes = ["a2a"]

    await invocation.service.invoke(
        ShadowAgentRequest(agent="shadow-a", data={"key": 42}),
        a2a=True, a2a_key="a2a-key-1",
        **invocation.kwargs,
    )

    ctx = invocation.service.executor.execute_attempt.await_args.kwargs["ctx"]
    assert ctx.extra["run_credential_overrides"] == overrides
    load.assert_awaited_once_with("a2a-key-1")


@pytest.mark.asyncio
async def test_invocation_without_a2a_key_keeps_context_free_of_overrides(invocation, monkeypatch):
    load = AsyncMock(return_value={})
    monkeypatch.setattr(module, "RunCredentialService", lambda session: SimpleNamespace(load_overrides=load))
    invocation.agent.execution_modes = ["a2a"]

    await invocation.service.invoke(
        ShadowAgentRequest(agent="shadow-a", data={}),
        a2a=True, **invocation.kwargs,
    )
    # No key: nothing is loaded, no overrides leak into the context.
    ctx = invocation.service.executor.execute_attempt.await_args.kwargs["ctx"]
    assert "run_credential_overrides" not in ctx.extra
    load.assert_not_awaited()


@pytest.mark.asyncio
async def test_a2a_invocation_with_empty_overrides_keeps_context_clean(invocation, monkeypatch):
    load = AsyncMock(return_value={})
    monkeypatch.setattr(module, "RunCredentialService", lambda session: SimpleNamespace(load_overrides=load))
    invocation.agent.execution_modes = ["a2a"]

    await invocation.service.invoke(
        ShadowAgentRequest(agent="shadow-a", data={}),
        a2a=True, a2a_key="a2a-key-2",
        **invocation.kwargs,
    )
    ctx = invocation.service.executor.execute_attempt.await_args.kwargs["ctx"]
    assert "run_credential_overrides" not in ctx.extra
    load.assert_awaited_once_with("a2a-key-2")
