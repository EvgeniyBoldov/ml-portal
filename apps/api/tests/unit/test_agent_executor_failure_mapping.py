from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.runtime.agent_executor import AgentExecutor
from app.agents.context import ToolContext
from app.agents.execution_preflight import ExecutionMode
from app.agents.runtime.agent import AgentToolRuntime
from app.runtime.events import RuntimeEvent
from app.runtime.events import OrchestrationPhase, RuntimeEventType
from app.runtime.turn_state import RuntimeTurnState
from app.services.runtime_event_logger import RuntimeEventLogger, RuntimeLogContext, RuntimeLoggingLevel
from app.runtime.orchestrator_contracts import (
    TaskCompletionDeclaration,
    TaskExecutionError,
    TaskRequest,
    parse_task_completion_declaration,
)


def _request() -> TaskRequest:
    return TaskRequest(task_id="generate_file", executor="direct_answer", intent="generate", instructions="Generate a file")


@pytest.mark.asyncio
async def test_technical_failure_uses_error_path() -> None:
    executor = AgentExecutor(session=AsyncMock(), llm_client=AsyncMock())

    async def emit_error(*, ctx, **_kwargs):
        ctx.extra["agent_execution_failure"] = {
            "code": "llm_rate_limited", "message": "limited", "retryable": True,
            "details": {"status_code": 429, "provider_message": "Please try again in 3s"},
        }
        yield RuntimeEvent.error("limited", retryable=True)

    executor.execute = emit_error  # type: ignore[method-assign]
    with pytest.raises(TaskExecutionError, match="limited") as raised:
        await executor.execute_attempt(request=_request(), runtime_state=SimpleNamespace(), messages=[], ctx=SimpleNamespace(extra={}), user_id=AsyncMock(), tenant_id=AsyncMock())
    assert raised.value.details["provider_message"] == "Please try again in 3s"
    assert raised.value.details["status_code"] == 429


@pytest.mark.asyncio
async def test_terminal_contract_error_preserves_validation_and_tool_receipt(monkeypatch) -> None:
    executor = AgentExecutor(session=AsyncMock(), llm_client=AsyncMock())
    request = _request()
    ctx = ToolContext(user_id=uuid4(), tenant_id=uuid4())
    state = RuntimeTurnState(
        run_id=uuid4(), user_id=ctx.user_id, tenant_id=ctx.tenant_id, goal=request.instructions,
    )
    monkeypatch.setattr(executor, "_prepare_sub_agent_request", AsyncMock(return_value=SimpleNamespace(
        agent=SimpleNamespace(slug=request.executor), agent_slug=request.executor, agent_version=None,
        missing_requirements=None, mode=ExecutionMode.FULL, prompt=None, rbac_audit={},
        resolved_operations=[], resolved_data_instances=[], execution_graph=None,
    )))
    validation_errors = ["completion: field required"]

    async def runtime_events(**_kwargs):
        yield RuntimeEvent.tool_call(tool="test.read", call_id="call-1", arguments={})
        yield RuntimeEvent.tool_result(tool="test.read", call_id="call-1", success=True, data={"value": 1})
        yield RuntimeEvent.error(
            "Invalid task completion declaration", error_code="output_contract_invalid", retryable=False,
            retry_scope="terminal_contract", validation_stage="agent_terminal_response",
            validation_errors=validation_errors,
        )

    monkeypatch.setattr(executor._tool_runtime, "execute", runtime_events)
    with pytest.raises(TaskExecutionError) as raised:
        await executor.execute_attempt(
            request=request, runtime_state=state, messages=[], ctx=ctx,
            user_id=ctx.user_id, tenant_id=ctx.tenant_id,
        )

    failure = raised.value
    assert failure.code == "agent_task_completion_invalid"
    assert failure.retryable is False
    assert failure.details["retry_scope"] == "terminal_contract"
    assert failure.details["validation_stage"] == "agent_terminal_response"
    assert failure.details["validation_errors"] == validation_errors
    receipts = failure.details["runtime_observed_partial"]["receipts"]
    assert [receipt["call_id"] for receipt in receipts] == ["call-1"]


@pytest.mark.asyncio
async def test_agent_declaration_is_paired_with_runtime_evidence() -> None:
    executor = AgentExecutor(session=AsyncMock(), llm_client=AsyncMock())

    async def emit_result(*, ctx, **_kwargs):
        ctx.extra["agent_execution_result"] = TaskCompletionDeclaration(completion="fulfilled", report="done", outputs={"answer": {"kind": "value", "value": "ok"}})
        ctx.extra["agent_execution_verified"] = {"artifacts": [{"artifact_ref": "artifact-1"}]}
        yield RuntimeEvent.status("done")

    executor.execute = emit_result  # type: ignore[method-assign]
    receipt = await executor.execute_attempt(request=_request(), runtime_state=SimpleNamespace(), messages=[], ctx=SimpleNamespace(extra={}), user_id=AsyncMock(), tenant_id=AsyncMock())
    assert receipt.declaration.outputs["answer"].value == "ok"
    assert receipt.verified["artifacts"][0]["artifact_ref"] == "artifact-1"


@pytest.mark.asyncio
async def test_missing_terminal_declaration_is_not_retryable() -> None:
    executor = AgentExecutor(session=AsyncMock(), llm_client=AsyncMock())

    async def emit_nothing(*, ctx, **_kwargs):
        yield RuntimeEvent.status("agent_finished_without_terminal_contract")

    executor.execute = emit_nothing  # type: ignore[method-assign]
    with pytest.raises(TaskExecutionError) as error:
        await executor.execute_attempt(
            request=_request(), runtime_state=SimpleNamespace(), messages=[],
            ctx=SimpleNamespace(extra={}), user_id=AsyncMock(), tenant_id=AsyncMock(),
        )

    assert error.value.code == "agent_task_completion_missing"
    assert error.value.retryable is False
    assert error.value.details["validation_stage"] == "agent_terminal_response"


def test_terminal_schema_rejects_unknown_output_fields() -> None:
    with pytest.raises(ValueError):
        parse_task_completion_declaration('{"completion":"fulfilled","report":"ready","outputs":{},"needs":[],"checkpoint":{}}')


def test_terminal_declaration_accepts_a_standalone_json_fence() -> None:
    raw = """```json
{"completion":"fulfilled","report":"ready","outputs":{},"needs":[]}
```"""

    declaration = parse_task_completion_declaration(
        AgentExecutor._unwrap_terminal_json_fence(raw)
    )

    assert declaration.completion_claim == "fulfilled"


def test_terminal_declaration_does_not_accept_prose_around_json_fence() -> None:
    raw = """Here is the result:
```json
{"completion":"fulfilled","report":"ready","outputs":{},"needs":[]}
```"""

    with pytest.raises(ValueError):
        parse_task_completion_declaration(AgentExecutor._unwrap_terminal_json_fence(raw))


def test_terminal_declaration_rejects_duplicate_need_refs() -> None:
    with pytest.raises(ValueError, match="unique refs"):
        parse_task_completion_declaration(
            '{"completion":"needs","report":"Need inputs","outputs":{},"needs":['
            '{"ref":"target","key":"target","kind":"data","description":"First","schema":{},"required":true,"context":{}},'
            '{"ref":"target","key":"another_target","kind":"data","description":"Second","schema":{},"required":true,"context":{}}]}'
        )


def test_terminal_declaration_preserves_advisory_need_schema() -> None:
    declaration = parse_task_completion_declaration(
        '{"completion":"needs","answer":"Need input","needs":['
        '{"ref":"target","key":"target","description":"Target","schema":{"type":"not-a-json-schema-type"}}]}'
    )
    assert declaration.needs[0].json_schema == {"type": "not-a-json-schema-type"}


def test_runtime_fallback_is_a_valid_unfulfillable_terminal_declaration() -> None:
    declaration = parse_task_completion_declaration(
        AgentToolRuntime._runtime_unfulfillable_declaration(3)
    )

    assert declaration.completion_claim == "unfulfillable"
    assert declaration.limitation is not None
    assert declaration.limitation.code == "agent_terminal_declaration_missing"


def test_operation_timeout_is_capped_by_remaining_wall_budget() -> None:
    assert AgentToolRuntime._effective_tool_timeout_s(
        configured_timeout_ms=60_000,
        remaining_wall_time_ms=250,
    ) == 0.25


def test_terminal_prompt_can_build_task_schema() -> None:
    task = TaskRequest(
        task_id="answer", executor="direct_answer", intent="answer",
        instructions="Answer", expected_outputs=[{"key": "answer", "description": "Answer"}],
    )
    prompt = AgentExecutor._with_terminal_contract_prompt("agent prompt", task)
    assert "RUNTIME TASK COMPLETION DECLARATION" in prompt
    assert '"answer"' in prompt


def test_provider_terminal_schema_matches_need_and_limitation_contract() -> None:
    import jsonschema

    from app.runtime.orchestrator_contracts import task_completion_json_schema

    schema = task_completion_json_schema(_request())
    malformed = {
        "completion": "unfulfillable",
        "report": "failed",
        "outputs": {},
        "needs": [{"ref": "x"}],
        "limitation": {"reason": "missing runtime result"},
    }
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(schema).validate(malformed)


@pytest.mark.asyncio
async def test_resume_uses_checkpoint_version_for_preflight(monkeypatch) -> None:
    executor = AgentExecutor(session=AsyncMock(), llm_client=AsyncMock())
    preflight = AsyncMock(side_effect=asyncio.TimeoutError)
    monkeypatch.setattr(executor, "_prepare_sub_agent_request", preflight)
    version = uuid4()
    request = _request()
    request.resume_checkpoint = {"agent_version_id": str(version)}

    with pytest.raises(TaskExecutionError, match="Preflight timed out"):
        await executor.execute_attempt(
            request=request, runtime_state=SimpleNamespace(), messages=[],
            ctx=SimpleNamespace(extra={}), user_id=uuid4(), tenant_id=uuid4(),
            agent_version_id=uuid4(),
        )

    assert preflight.await_args.kwargs["agent_version_id"] == version


@pytest.mark.asyncio
@pytest.mark.parametrize(("checkpoint", "reason"), [
    ({}, "checkpoint_agent_version_missing"),
    ({"agent_version_id": None}, "checkpoint_agent_version_missing"),
    ({"agent_version_id": ""}, "checkpoint_agent_version_invalid"),
    ({"agent_version_id": "bad-id"}, "checkpoint_agent_version_invalid"),
])
async def test_resume_rejects_missing_or_invalid_checkpoint_version(monkeypatch, checkpoint, reason) -> None:
    executor = AgentExecutor(session=AsyncMock(), llm_client=AsyncMock())
    preflight = AsyncMock()
    monkeypatch.setattr(executor, "_prepare_sub_agent_request", preflight)
    request = _request()
    request.interaction_history = [{"id": "pause-1", "response": True}]
    request.resume_checkpoint = checkpoint

    with pytest.raises(TaskExecutionError) as error:
        await executor.execute_attempt(
            request=request, runtime_state=SimpleNamespace(), messages=[],
            ctx=SimpleNamespace(extra={}), user_id=uuid4(), tenant_id=uuid4(),
            agent_version_id=uuid4(),
        )

    assert error.value.details["reason_code"] == reason
    assert error.value.retryable is False
    preflight.assert_not_awaited()


@pytest.mark.asyncio
async def test_preflight_timeout_uses_dedicated_session(monkeypatch) -> None:
    """Cancelling preflight must not invalidate the plan-store session."""
    plan_session = AsyncMock()
    preflight_session = AsyncMock()
    state = SimpleNamespace(entered=False, exited=False)

    class SessionFactory:
        def __call__(self):
            return self

        async def __aenter__(self):
            state.entered = True
            return preflight_session

        async def __aexit__(self, *_args):
            state.exited = True

    seen_sessions = []

    class BlockingPreflight:
        def __init__(self, session):
            seen_sessions.append(session)

        async def prepare(self, **_kwargs):
            await asyncio.Event().wait()

    monkeypatch.setattr("app.runtime.agent_executor.ExecutionPreflight", BlockingPreflight)
    executor = AgentExecutor(session=plan_session, llm_client=AsyncMock())
    ctx = ToolContext(
        tenant_id=uuid4(),
        user_id=uuid4(),
        extra={"runtime_deps": {"session_factory": SessionFactory()}},
    )

    with pytest.raises(asyncio.TimeoutError):
        await executor._prepare_sub_agent_request(
            ctx=ctx,
            agent_slug="technical_writer",
            user_id=ctx.user_id,
            tenant_id=ctx.tenant_id,
            request_text="fill form",
            platform_config=None,
            agent_version_id=None,
            lifecycle_agent_execution_id=None,
            timeout_s=0.01,
        )

    assert seen_sessions == [plan_session, preflight_session]
    assert state.entered is True
    assert state.exited is True
    plan_session.rollback.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("origin,expected_ends", [("shadow", 1), ("chat", 0)])
async def test_cancelled_attempt_agent_end_ownership(monkeypatch, origin, expected_ends) -> None:
    """The executor owns the terminal agent_end only for a standalone journal.

    Chat roots persist agent lifecycles through the orchestrator events, so a
    cancelled executor attempt must not add a second agent_end there. A shadow
    (A2A/direct launch) journal still gets exactly one shielded cancelled
    agent_end from the executor, and cancellation keeps propagating.
    """
    executor = AgentExecutor(session=SimpleNamespace(scalar=AsyncMock(return_value="full")), llm_client=AsyncMock())
    run_id = uuid4()
    root_logger = RuntimeEventLogger(context=RuntimeLogContext(
        run_id=run_id, level=RuntimeLoggingLevel.NONE, origin=origin,
    ))
    recorded: list[RuntimeEvent] = []
    terminal_write_finished = asyncio.Event()

    async def record_event(self, event, *, phase):
        assert phase is OrchestrationPhase.AGENT
        recorded.append(event)
        if event.type is RuntimeEventType.AGENT_END:
            await asyncio.sleep(0.01)
            terminal_write_finished.set()
        return event

    monkeypatch.setattr(RuntimeEventLogger, "emit", record_event)
    execute_started = asyncio.Event()

    async def wait_until_cancelled(*, ctx, **_kwargs):
        execute_started.set()
        await asyncio.Event().wait()
        if False:
            yield RuntimeEvent.status("unreachable")

    executor.execute = wait_until_cancelled  # type: ignore[method-assign]
    ctx = ToolContext(
        tenant_id=uuid4(), user_id=uuid4(),
        extra={"runtime_event_logger": root_logger},
    )
    attempt = asyncio.create_task(executor.execute_attempt(
        request=_request(), runtime_state=SimpleNamespace(register_descendant_logging_level=Mock()), messages=[], ctx=ctx,
        user_id=ctx.user_id, tenant_id=ctx.tenant_id,
        lifecycle_agent_execution_id="agent-execution-1",
        runtime_log_parent={"entity_type": "task", "entity_id": "task-1"},
    ))

    await asyncio.wait_for(execute_started.wait(), timeout=1)
    attempt.cancel()
    with pytest.raises(asyncio.CancelledError):
        await attempt

    terminal_events = [event for event in recorded if event.type is RuntimeEventType.AGENT_END]
    assert len(terminal_events) == expected_ends
    if expected_ends:
        assert terminal_events[0].data["status"] == "cancelled"
        assert terminal_events[0].data["outcome"] == "cancelled"
        assert terminal_write_finished.is_set()
    assert ctx.extra["runtime_event_logger"] is root_logger
