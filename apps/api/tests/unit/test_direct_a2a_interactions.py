from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.api.v1.routers import a2a
from app.runtime.interaction import InteractionQuestion, InteractionRequester, InteractionRequired, RuntimeInteraction
from app.services import durable_runtime_execution as execution
from app.services.a2a_results import result_payload
from app.services.durable_runtime_service import DURABLE_CHECKPOINT_VERSION, DurableRuntimeClaim


@pytest.mark.asyncio
async def test_interactive_slug_uses_durable_run_with_original_direct_input(monkeypatch):
    owner, tenant = uuid4(), uuid4()
    body = a2a.TaskRequest(
        task_id="task-direct", conversation_id="chat", agent="a2a-only",
        data={"rows": [1, True, None]}, allow_input=True, allow_confirmation=True,
    )
    session = AsyncMock()
    runs = SimpleNamespace(lock_admission_key=AsyncMock())
    admit = AsyncMock(return_value=SimpleNamespace(run_id=uuid4()))
    validate = AsyncMock()
    monkeypatch.setattr(a2a, "_route_agent", AsyncMock(return_value=("a2a-only", "a2a_agent")))
    monkeypatch.setattr(a2a, "get_settings", lambda: SimpleNamespace(DURABLE_RUNTIME_ENABLED=True))
    monkeypatch.setattr(a2a, "_execution_owner", AsyncMock(return_value=(owner, tenant, None)))
    monkeypatch.setattr(a2a, "DurableRuntimeIntegrationService", lambda _: SimpleNamespace(runs=runs, admit=admit))
    monkeypatch.setattr(a2a, "ShadowInvocationRepository", lambda _: SimpleNamespace(by_a2a_key=AsyncMock(return_value=None)))
    monkeypatch.setattr(a2a, "ShadowAgentService", lambda *_: SimpleNamespace(validate=validate))
    monkeypatch.setattr(a2a, "get_llm_client", lambda: None)
    principal = a2a.TaskPrincipal("caller", owner)

    accepted = await a2a.admit_task(body, session, principal, SimpleNamespace(state=SimpleNamespace()))

    assert accepted.task_id == body.task_id
    kwargs = admit.await_args.kwargs
    assert kwargs["direct_agent"]["data"] == body.data
    assert kwargs["a2a_context"]["agent"] == "a2a-only"
    assert kwargs["a2a_context"]["allow_input"] is kwargs["a2a_context"]["allow_confirmation"] is True
    assert validate.await_args.args[0].agent == "a2a-only"
    assert validate.await_args.kwargs["a2a"] is True
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_direct_agent_resumes_text_then_bound_confirmation(monkeypatch):
    claim = DurableRuntimeClaim(uuid4(), uuid4(), uuid4(), uuid4(), 1, "accepted", None)
    session = AsyncMock()
    segment = execution.DurableExecutionSegment(session, claim)
    segment.a2a_input_allowed = segment.a2a_confirmation_allowed = True
    segment.finish = AsyncMock()
    segment.fence_effect = AsyncMock()
    recipient = {"agent": "a2a-only", "task_id": "test-task", "conversation_id": "test-chat"}
    run = SimpleNamespace(id=claim.run_id, admission_key="key", request_payload={
        "direct_agent": {"agent": "a2a-only", "data": {"rows": [1, 2]}},
    })
    owner, tenant, chat = uuid4(), uuid4(), uuid4()
    source = InteractionRequester(
        stage="agent", entity_id="agent-exec", task_id=str(run.id), agent_slug="a2a-only",
    )
    question = RuntimeInteraction.create(
        InteractionQuestion(question="Какой проект?"), source, checkpoint={"agent_version_id": str(uuid4())},
    )
    confirmation = RuntimeInteraction.create(
        InteractionQuestion(question="Создать запись?", response_type="boolean"), source,
        checkpoint={"agent_version_id": question.checkpoint["agent_version_id"], "tool_ledger": {"entries": []}},
        operation={"operation_fingerprint": "bound-op", "a2a_target_bound": True},
    )
    invoke = AsyncMock(side_effect=[
        InteractionRequired(question), InteractionRequired(confirmation), SimpleNamespace(result=[1, True, None]),
    ])
    issue = Mock(return_value=("signed-approval", None))
    monkeypatch.setattr(execution, "ShadowAgentService", lambda *_: SimpleNamespace(invoke=invoke))
    monkeypatch.setattr(execution, "get_confirmation_service", lambda: SimpleNamespace(issue=issue))

    async def execute():
        await execution._execute_direct_agent(
            segment, session=session, llm_client=None, run=run, chat_id=chat, user_id=owner,
            tenant_id=tenant, recipient=recipient,
        )
        result = segment.finish.await_args
        return result.args[0], result.kwargs

    def resume(context, signal_type, answer):
        segment.claim = replace(segment.claim, segment_id=uuid4(), claim_id=uuid4(), context={
            "version": DURABLE_CHECKPOINT_VERSION, "context": context,
            "resume": {"pause_id": context["pause_id"], "signal_type": signal_type, "payload": {"response": answer}},
        })

    status, data = await execute()
    assert status == "waiting_input" and data["context"]["pause_id"] == question.id
    resume(data["context"], "a2a_input", "ПРОЕКТ")
    status, data = await execute()
    assert status == "waiting_confirmation" and data["context"]["pause_id"] == confirmation.id
    text_resume = invoke.await_args.kwargs["direct"]
    assert text_resume.checkpoint == question.checkpoint
    assert text_resume.answers[0]["response"] == "ПРОЕКТ"

    resume(data["context"], "a2a_confirmation", True)
    status, data = await execute()
    assert status == "completed"
    final = invoke.await_args.kwargs["direct"]
    assert final.checkpoint == confirmation.checkpoint
    assert final.confirmation_tokens == ["signed-approval"]
    assert final.confirmed_task_id == str(run.id)
    assert [answer["response"] for answer in final.answers] == ["ПРОЕКТ", True]
    assert all(call.args[0].agent == "a2a-only" and call.args[0].data == {"rows": [1, 2]}
               for call in invoke.await_args_list)
    issue.assert_called_once_with(fingerprint="bound-op", user_id=owner, chat_id=chat)
    event = SimpleNamespace(id=uuid4(), recipient={"a2a": recipient}, kind="completed", payload=data["public_payload"])
    assert result_payload(event)["result"] == [1, True, None]
