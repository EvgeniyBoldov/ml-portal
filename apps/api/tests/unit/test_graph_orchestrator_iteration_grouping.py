from __future__ import annotations

import json
from uuid import uuid4

import pytest

from app.runtime.orchestrator import GraphOrchestrator
from app.runtime.orchestrator_contracts import (
    TaskCompletionDeclaration, TaskExecutionReceipt, IterationProposal,
    PlannedTask, SynthesisBrief, TaskExecutionError, TaskResolution, TerminalKind,
)
from app.runtime.plan_store import InMemoryPlanStore


class AsyncMemoryStore:
    def __init__(self) -> None:
        self.inner = InMemoryPlanStore()
        self.plan = self.inner.create(goal="goal", root_run_id=str(uuid4()), tenant_id="tenant")

    async def snapshot(self, plan_id): return self.inner.snapshot(str(plan_id))
    async def apply_iteration(self, plan_id, proposal, **kwargs): return self.inner.apply_iteration(str(plan_id), proposal, **kwargs)
    async def next_decision(self, plan_id): return self.inner.next_decision(str(plan_id))
    async def claim_task(self, plan_id, task_id): return self.inner.claim_task(str(plan_id), task_id)
    async def claim_checkpoint(self, plan_id, kind): return self.inner.claim_checkpoint(str(plan_id), kind)
    async def task_request(self, plan_id, task_id, **kwargs): return self.inner.task_request(str(plan_id), task_id, **kwargs)
    async def finish_attempt(self, plan_id, task_id, **kwargs): return self.inner.finish_attempt(str(plan_id), task_id, **kwargs)
    async def finish_failure(self, plan_id, task_id, failure, **kwargs): return self.inner.finish_failure(str(plan_id), task_id, failure, **kwargs)
    async def complete_synthesis(self, plan_id): return self.inner.complete_synthesis(str(plan_id))
    async def pause_timer(self, plan_id, payload, **kwargs): return self.inner.pause_timer(str(plan_id), payload)
    async def resume_timer(self, plan_id, pause_id, **kwargs): return self.inner.resume_timer(str(plan_id), pause_id, **kwargs)
    async def mark_failed(self, plan_id, code, message): return self.inner.mark_failed(str(plan_id), code, message)
    async def recover_stale_claims(self, plan_id, **kwargs): return self.inner.recover_stale_claims(str(plan_id), **kwargs)
    async def link_attempt_execution(self, plan_id, task_id, agent_execution_id, **kwargs): return self.inner.link_attempt_execution(str(plan_id), task_id, agent_execution_id, **kwargs)


class Planner:
    async def plan(self, *, request, **kwargs):
        return IterationProposal(tasks=[], terminal=TerminalKind.SYNTHESIS, synthesis_brief=SynthesisBrief(user_question="goal", planned_work="none", purpose="answer", answer_requirements="short"))


class Executor:
    async def execute_attempt(self, *, request, **kwargs):
        return TaskExecutionReceipt(declaration=TaskCompletionDeclaration(completion="fulfilled", report="done"), verified={})


class Synthesizer:
    async def stream(self, *, runtime_state, run_id, **kwargs):
        runtime_state.final_answer = "answer"
        from app.runtime.events import RuntimeEvent
        yield RuntimeEvent.final("answer", sources=[], run_id=str(run_id), attachments=[])


@pytest.mark.asyncio
@pytest.mark.parametrize("after_task", [False, True])
async def test_durable_timer_pause_before_initial_plan_and_after_task(after_task):
    from app.runtime.planner.graph_planner import TimerPauseRequired

    class TimerPlanner:
        calls = 0

        async def plan(self, *, request, **kwargs):
            self.calls += 1
            if after_task and self.calls == 1:
                return IterationProposal(tasks=[PlannedTask(
                    task_id="inspect", executor="research", intent="inspect", instructions="inspect",
                )], terminal=TerminalKind.PLANNER)
            raise TimerPauseRequired({
                "wake_at": "2026-11-27T12:00:00+00:00", "reason": "Recheck later",
                "next_check": "Read the source again", "user_update": "I will check later.",
            }, {"request": request.model_dump(mode="json"), "tool_results": []})

    class TimerExecutor:
        async def execute_attempt(self, *, request, **kwargs):
            return TaskExecutionReceipt(
                declaration=TaskCompletionDeclaration(completion="fulfilled", report="observed"),
                verified={},
            )

    store = AsyncMemoryStore()
    planner = TimerPlanner()
    events = [event async for event in GraphOrchestrator(
        store=store, planner=planner, executor=TimerExecutor(), synthesizer=Synthesizer(),
    ).run(
        plan_id=store.plan["id"], goal="goal",
        available_agents=[{"slug": "research", "supports_dynamic_contracts": True}],
        planner_kwargs={"timer_enabled": True},
    )]
    snapshot = await store.snapshot(store.plan["id"])
    assert snapshot["status"] == "waiting_timer"
    timer_events = [event.to_runtime_event() for event in events if event.get("type") == "timer_pause"]
    assert len(timer_events) == 1
    assert timer_events[0].data["iteration_id"]
    assert bool(timer_events[0].data["checkpoint_id"]) == after_task
    assert snapshot["pauses"][0]["kind"] == "timer"
    if after_task:
        assert snapshot["tasks"]["inspect"]["status"] == "completed"
        assert snapshot["iterations"][0]["checkpoint_status"] == "idle"
    else:
        assert snapshot["iterations"] == []
    pause = snapshot["pauses"][0]
    await store.resume_timer(
        store.plan["id"], pause["id"], planned_wake_at=pause["payload"]["wake_at"],
        actual_wake_at="2026-11-27T12:05:00+00:00",
    )
    await store.resume_timer(
        store.plan["id"], pause["id"], planned_wake_at=pause["payload"]["wake_at"],
        actual_wake_at="2026-11-27T12:05:00+00:00",
    )
    assert (await store.snapshot(store.plan["id"]))["status"] == "active"


@pytest.mark.asyncio
async def test_agent_runtime_failure_persists_observed_receipts_into_partial_synthesis(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.agents.context import ToolContext
    from app.runtime.agent_executor import AgentExecutor
    from app.runtime.memory.tool_ledger import ToolLedger
    from app.runtime.events import RuntimeEvent
    from app.runtime.orchestrator_contracts import ResolutionAction
    from app.runtime.synthesis_context import SynthesisContextBuilder

    class ReplanAfterFailure:
        calls = 0

        async def plan(self, *, request, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return IterationProposal(tasks=[PlannedTask(
                    task_id="work", executor="research", intent="inspect", instructions="inspect",
                )], terminal=TerminalKind.SYNTHESIS, synthesis_brief=SynthesisBrief(
                    user_question="goal", planned_work="inspect", purpose="answer", answer_requirements="short"))
            return IterationProposal(tasks=[], terminal=TerminalKind.SYNTHESIS,
                resolutions=[TaskResolution(task_id="work", action=ResolutionAction.REPORT_UNRESOLVED,
                    reason="Agent final generation failed after the source call.")],
                synthesis_brief=SynthesisBrief(user_question="goal", planned_work="inspect",
                    purpose="answer", answer_requirements="short"))

    class ObservedState(State):
        execution_limitations = []
        tool_ledger = ToolLedger()

    state = ObservedState()
    entry = state.tool_ledger.register_call(operation="result.read", call_id="read-1",
        arguments={"result_id": "source-1"}, iteration=0, agent_slug="research", phase_id="work")
    state.tool_ledger.register_result(call_id="read-1", success=True, data={"records": [{"v": 1}]},
        result_id="source-1", result_observation={"result_id": "source-1", "revision": 2,
            "offset": 10, "limit": 1, "read_complete": False, "next_offset": 11})
    entry.sources = [{"source_id": "doc", "chunk_id": "chunk-7", "text": "observed passage"}]

    class RuntimeFailingExecutor:
        async def execute_attempt(self, *, request, runtime_state, **kwargs):
            agent_executor = AgentExecutor(session=AsyncMock(), llm_client=AsyncMock())
            user_id, tenant_id = uuid4(), uuid4()
            ctx = ToolContext(user_id=user_id, tenant_id=tenant_id, extra={})

            async def fail_after_tool(*, task, ctx, runtime_state, **_kwargs):
                verified = AgentExecutor._verified_task_result(task=task,
                    ledger_entries=runtime_state.tool_ledger.entries,
                    sources=entry.sources, verified_artifacts=[{"artifact_id": "created-file", "file_name": "report.pdf"}])
                ctx.extra["agent_execution_failure"] = {"code": "llm_failed", "message": "final answer generation failed",
                    "retryable": False, "details": {"runtime_observed_partial": verified}}
                yield RuntimeEvent.error("final answer generation failed", retryable=False)

            agent_executor.execute = fail_after_tool
            return await agent_executor.execute_attempt(request=request, runtime_state=runtime_state,
                messages=[], ctx=ctx, user_id=user_id, tenant_id=tenant_id)

    class CaptureSynthesizer:
        context = None

        async def stream(self, *, synthesis_context, runtime_state, run_id, **kwargs):
            self.context = synthesis_context
            runtime_state.final_answer = "partial answer"
            yield RuntimeEvent.final("partial answer", sources=synthesis_context["sources"],
                run_id=str(run_id), attachments=synthesis_context["artifacts"])

    store = AsyncMemoryStore()
    synthesizer = CaptureSynthesizer()
    monkeypatch.setattr("app.runtime.datastore_context.load_result_catalog", AsyncMock(return_value=([], "available")))
    events = [event async for event in GraphOrchestrator(store=store, planner=ReplanAfterFailure(),
        executor=RuntimeFailingExecutor(), synthesizer=synthesizer).run(
            plan_id=store.plan["id"], goal="goal", available_agents=[{"slug": "research"}],
            planner_kwargs={"runtime_state": state})]
    snapshot = store.inner.get(store.plan["id"])
    failed = snapshot["tasks"]["work"]["result"]
    assert snapshot["tasks"]["work"]["status"] == "failed"
    assert failed["verified"]["receipts"][0]["result_id"] == "source-1"
    assert failed["verified"]["artifacts"][0]["artifact_id"] == "created-file"
    assert synthesizer.context is not None
    assert synthesizer.context["artifacts"][0]["artifact_id"] == "created-file"
    assert synthesizer.context["sources"][0]["source_id"] == "doc"
    assert synthesizer.context["completed_task_reports"][0]["verified_result_refs"][0]["result_id"] == "source-1"
    assert synthesizer.context["limitations"][0]["reason_code"] == "llm_failed"
    assert events[-1]["status"] == "completed", events[-1]


def test_unresolved_continuation_closes_its_original_task() -> None:
    latest = GraphOrchestrator._latest_resolutions([
        {"task_id": "original", "action": "continue_with_tasks", "replacement_task_ids": ["retry"]},
        {"task_id": "retry", "action": "report_unresolved", "reason": "agent_precheck_failed"},
    ])

    assert GraphOrchestrator._continuation_is_disposed(
        latest["original"],
        prior_tasks={"retry": {"status": "failed"}},
        latest_resolutions=latest,
    )
    assert not GraphOrchestrator._continuation_is_disposed(
        latest["original"],
        prior_tasks={"retry": {"status": "failed"}},
        latest_resolutions={"original": latest["original"]},
    )
    nested = GraphOrchestrator._latest_resolutions([
        {"task_id": "original", "action": "continue_with_tasks", "replacement_task_ids": ["retry-1"]},
        {"task_id": "retry-1", "action": "continue_with_tasks", "replacement_task_ids": ["retry-2"]},
        {"task_id": "retry-2", "action": "report_unresolved", "reason": "agent_precheck_failed"},
    ])
    assert GraphOrchestrator._continuation_is_disposed(
        nested["original"],
        prior_tasks={"retry-1": {"status": "failed"}, "retry-2": {"status": "failed"}},
        latest_resolutions=nested,
    )


class State:
    final_answer = None


@pytest.mark.asyncio
async def test_empty_synthesis_iteration_ends_without_checkpoint_task() -> None:
    store = AsyncMemoryStore()
    events = [event async for event in GraphOrchestrator(store=store, planner=Planner(), executor=Executor(), synthesizer=Synthesizer()).run(plan_id=store.plan["id"], goal="goal", available_agents=[], planner_kwargs={"runtime_state": State()})]
    assert events[-1]["status"] == "completed"
    assert store.inner.get(store.plan["id"])["tasks"] == {}
    trace_iteration_id = events[0]["runtime_event"].data["entity_id"]
    assert store.inner.get(store.plan["id"])["iterations"][0]["id"] == trace_iteration_id


@pytest.mark.asyncio
async def test_planned_synthesis_bounds_context_after_selected_run_materials_are_added() -> None:
    from app.runtime.run_context import RunContext
    from app.runtime.events import RuntimeEvent

    class SelectedMaterialPlanner:
        async def plan(self, *, request, **kwargs):
            return IterationProposal(tasks=[], terminal=TerminalKind.SYNTHESIS, synthesis_brief=SynthesisBrief(
                user_question="goal", planned_work="use selected evidence", purpose="answer",
                answer_requirements="Use the source", evidence_refs=[source_id],
            ))

    class CapturingSynthesizer:
        received_context = None

        async def stream(self, *, runtime_state, run_id, synthesis_context, **kwargs):
            self.received_context = synthesis_context
            runtime_state.final_answer = "answer"
            yield RuntimeEvent.final("answer", run_id=str(run_id))

    run_context = RunContext(original_request="goal")
    source_id = run_context.add_evidence("file.read", {}, {"content": "selected source " * 20_000})

    class RuntimeState:
        def __init__(self):
            self.final_answer = None
            self.deleted_artifact_ids = []
            self.execution_limitations = [{"message": "runtime limitation " * 2_000}]
            self.run_context = run_context

    store = AsyncMemoryStore()
    synthesizer = CapturingSynthesizer()
    events = [event async for event in GraphOrchestrator(
        store=store, planner=SelectedMaterialPlanner(), executor=Executor(), synthesizer=synthesizer,
    ).run(
        plan_id=store.plan["id"], goal="goal", available_agents=[],
        planner_kwargs={"runtime_state": RuntimeState(), "synthesis_context_max_chars": 4_000},
    )]

    context = synthesizer.received_context
    assert len(json.dumps(context, ensure_ascii=False, default=str)) <= 4_000
    assert context["run_context"]["original_request"] == "goal"
    assert context["run_context"]["selected_material_refs"] == [source_id]
    assert context["run_context"]["evidence"] == []
    assert context["evidence_coverage"] == "partial"
    assert any(item["kind"] == "evidence" and item["ref"] == source_id
               for item in context["withheld_materials"])
    assert any(item.get("code") == "synthesis_context_budget_exceeded"
               for item in context["limitations"])
    assert events[-1]["status"] == "completed"


@pytest.mark.asyncio
async def test_task_trace_closes_the_agent_and_step_under_the_persisted_iteration() -> None:
    class TaskPlanner:
        async def plan(self, *, request, **kwargs):
            return IterationProposal(
                tasks=[PlannedTask(
                    task_id="work", executor="research", intent="inspect", instructions="inspect",
                )],
                terminal=TerminalKind.SYNTHESIS,
                synthesis_brief=SynthesisBrief(
                    user_question="goal", planned_work="inspect", purpose="answer", answer_requirements="short",
                ),
            )

    store = AsyncMemoryStore()
    events = [event async for event in GraphOrchestrator(
        store=store, planner=TaskPlanner(), executor=Executor(), synthesizer=Synthesizer(),
    ).run(
        plan_id=store.plan["id"], goal="goal", available_agents=[{"slug": "research"}],
        planner_kwargs={"runtime_state": State()},
    )]
    runtime_events = [event["runtime_event"] for event in events if event.get("type") == "_runtime_event"]
    canonical_events = [event.to_runtime_event() for event in events]
    iteration_id = store.inner.get(store.plan["id"])["iterations"][0]["id"]
    task_planned = next(event for event in canonical_events if event.type.value == "task_planned")
    checkpoint_planned = next(event for event in canonical_events if event.type.value == "checkpoint_planned")
    checkpoint_decided = next(event for event in canonical_events if event.type.value == "checkpoint_decided")
    task_completed_index = next(index for index, event in enumerate(canonical_events) if event.type.value == "task_completed")
    checkpoint_decided_index = canonical_events.index(checkpoint_decided)
    iteration_end_index = next(index for index, event in enumerate(canonical_events) if event.type.value == "planner_iteration_end")
    step_start = next(event for event in runtime_events if event.type.value == "step_start")
    agent_start = next(event for event in runtime_events if event.type.value == "agent_start")
    agent_end = next(event for event in runtime_events if event.type.value == "agent_end")
    step_end = next(event for event in runtime_events if event.type.value == "step_end")

    assert step_start.data["parent_entity_id"] == iteration_id
    assert task_planned.data["parent_entity_id"] == iteration_id
    assert task_planned.data["status"] == "waiting"
    assert checkpoint_decided.data["entity_id"] == checkpoint_planned.data["entity_id"]
    assert checkpoint_planned.data["declared_next"] == "synthesis"
    assert checkpoint_decided.data["effective_next"] == "synthesis"
    assert task_completed_index < checkpoint_decided_index < iteration_end_index
    assert agent_start.data["parent_entity_id"] == step_start.data["entity_id"]
    assert agent_end.data["entity_id"] == agent_start.data["entity_id"]
    assert step_end.data["entity_id"] == step_start.data["entity_id"]


@pytest.mark.asyncio
async def test_a2a_launch_identity_is_stamped_on_agent_start() -> None:
    class TaskPlanner:
        async def plan(self, *, request, **kwargs):
            return IterationProposal(
                tasks=[PlannedTask(
                    task_id="work", executor="research", intent="inspect", instructions="inspect",
                )],
                terminal=TerminalKind.SYNTHESIS,
                synthesis_brief=SynthesisBrief(
                    user_question="goal", planned_work="inspect", purpose="answer", answer_requirements="short",
                ),
            )

    store = AsyncMemoryStore()
    events = [event async for event in GraphOrchestrator(
        store=store, planner=TaskPlanner(), executor=Executor(), synthesizer=Synthesizer(),
    ).run(
        plan_id=store.plan["id"], goal="goal", available_agents=[{"slug": "research"}],
        planner_kwargs={"runtime_state": State(), "a2a_launch": {
            "launch_source": "a2a", "a2a_task_id": "task-7", "a2a_conversation_id": "conv-7",
        }},
    )]
    runtime_events = [event["runtime_event"] for event in events if event.get("type") == "_runtime_event"]
    agent_start = next(event for event in runtime_events if event.type.value == "agent_start")
    assert agent_start.data["launch_source"] == "a2a"
    assert agent_start.data["a2a_task_id"] == "task-7"
    assert agent_start.data["a2a_conversation_id"] == "conv-7"


@pytest.mark.asyncio
async def test_iteration_limit_never_creates_a_hidden_finalize_iteration() -> None:
    class ContinuePlanner:
        calls = 0

        async def plan(self, *, request, **kwargs):
            self.calls += 1
            return IterationProposal(tasks=[PlannedTask(task_id="work", executor="research",
                intent="inspect", instructions="Inspect")], terminal=TerminalKind.PLANNER)

    store = AsyncMemoryStore()
    planner = ContinuePlanner()
    events = [event async for event in GraphOrchestrator(
        store=store, planner=planner, executor=Executor(), synthesizer=Synthesizer(),
    ).run(
        plan_id=store.plan["id"], goal="goal", available_agents=[{"slug": "research"}], max_steps=1,
        planner_kwargs={"runtime_state": State()},
    )]

    assert planner.calls == 1
    assert len(store.inner.get(store.plan["id"])["iterations"]) == 1
    assert store.inner.get(store.plan["id"])["last_failure"]["code"] == "iteration_limit_exceeded"
    assert events[-1]["error_code"] == "iteration_limit_exceeded"


@pytest.mark.asyncio
async def test_failed_task_overrides_declared_synthesis_checkpoint_with_planner() -> None:
    class ReplanPlanner:
        calls = 0

        async def plan(self, *, request, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return IterationProposal(
                    tasks=[PlannedTask(
                        task_id="work", executor="research", intent="inspect", instructions="inspect",
                    )],
                    terminal=TerminalKind.SYNTHESIS,
                    synthesis_brief=SynthesisBrief(
                        user_question="goal", planned_work="inspect", purpose="answer", answer_requirements="short",
                    ),
                )
            return IterationProposal(
                tasks=[], terminal=TerminalKind.SYNTHESIS,
                synthesis_brief=SynthesisBrief(
                    user_question="goal", planned_work="inspection failed", purpose="answer", answer_requirements="report limitation",
                ),
                resolutions=[TaskResolution(
                    task_id="work", action="report_unresolved", reason="agent failed",
                )],
            )

    class FailingExecutor:
        async def execute_attempt(self, *, request, **kwargs):
            raise TaskExecutionError("agent failed", code="agent_failed", retryable=False)

    store = AsyncMemoryStore()
    events = [event async for event in GraphOrchestrator(
        store=store, planner=ReplanPlanner(), executor=FailingExecutor(),
        synthesizer=Synthesizer(), max_attempts=1,
    ).run(
        plan_id=store.plan["id"], goal="goal", available_agents=[{"slug": "research"}],
        planner_kwargs={"runtime_state": State()},
    )]
    decisions = [
        event.to_runtime_event()
        for event in events
        if event.get("type") == "checkpoint_decided"
    ]

    assert decisions[0].data["declared_next"] == "synthesis"
    assert decisions[0].data["effective_next"] == "planner"
    assert decisions[0].data["reason"] == "task_failure"
