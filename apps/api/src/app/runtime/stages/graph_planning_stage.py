"""Persisted graph planning stage used by the RuntimePipeline."""
from __future__ import annotations

import asyncio

from dataclasses import dataclass
from enum import Enum
from typing import Any, AsyncIterator, Dict, List, Optional
from uuid import UUID

from app.agents.context import ToolContext
from app.runtime.contracts import PipelineRequest, PipelineStopReason
from app.runtime.envelope import PhasedEvent
from app.runtime.events import OrchestrationPhase, RuntimeEvent, RuntimeEventType
from app.runtime.entity_ids import runtime_task_id
from app.runtime.orchestrator import GraphOrchestrator
from app.runtime.partial_answer import stream_partial_answer
from app.runtime.plan_store import SqlPlanStore
from app.runtime.turn_state import RuntimeTurnState
from app.runtime.interaction import interaction_from_context
from app.services.runtime_hitl_protocol_service import RuntimeHitlProtocolService
from app.runtime.memory.service import MemorySnapshot
from app.runtime.memory.execution_context import memory_execution_context
from app.runtime.phase_limits import iter_with_phase_deadline


class GraphPlanningOutcomeKind(str, Enum):
    COMPLETED = "completed"
    PAUSED = "paused"
    WAITING_TIMER = "waiting_timer"
    FAILED = "failed"


@dataclass
class GraphPlanningOutcome:
    kind: GraphPlanningOutcomeKind
    stop_reason: PipelineStopReason
    pause_question: Optional[str] = None
    pause_message: Optional[str] = None
    pause_context: Optional[Dict[str, Any]] = None


class GraphPlanningStage:
    """Create/resume a persisted plan and stream its deterministic execution."""

    def __init__(self, *, orchestrator: GraphOrchestrator, store: SqlPlanStore, max_steps: int) -> None:
        self._orchestrator = orchestrator
        self._store = store
        self._max_steps = max_steps
        self.outcome: Optional[GraphPlanningOutcome] = None

    async def run(
        self,
        *,
        runtime_state: RuntimeTurnState,
        request: PipelineRequest,
        ctx: ToolContext,
        user_id: UUID,
        tenant_id: UUID,
        available_agents: List[Dict[str, Any]],
        platform_config: Dict[str, Any],
        planner_rbac_audit: Optional[Dict[str, Any]] = None,
        planner_memory_context: Optional[List[Dict[str, Any]]] = None,
        task_brief: Optional[Dict[str, Any]] = None,
        durable_memory_snapshot: Optional[MemorySnapshot] = None,
        orchestrator_id: Optional[str] = None,
        runtime_limits: Optional[Dict[str, int]] = None,
    ) -> AsyncIterator[PhasedEvent]:
        phase_started_at = asyncio.get_running_loop().time()
        pause_question: Optional[str] = None
        pause_message: Optional[str] = None
        confirmation_context: Optional[Dict[str, Any]] = None
        timer_context: Optional[Dict[str, Any]] = None
        open_iteration: dict[str, Any] | None = None
        runtime_sink = ctx.extra.get("runtime_event_logger") if isinstance(ctx.extra, dict) else None
        if runtime_sink is not None:
            async def emit_planner_event(event: RuntimeEvent) -> None:
                nonlocal pause_question
                if event.type == RuntimeEventType.WAITING_INPUT:
                    pause_question = str(event.data.get("question") or "").strip() or None
                await runtime_sink.emit(event, phase=OrchestrationPhase.PLANNER)

            self._orchestrator.event_sink = emit_planner_event
        durable_runtime = request.continuation_meta.get("durable_runtime") is True
        durable_segment = ctx.extra.get("durable_segment")
        if durable_runtime and isinstance(self._store, SqlPlanStore) and durable_segment is None:
            raise RuntimeError("durable graph execution requires an active durable segment fence")
        if durable_runtime and durable_segment is not None and hasattr(self._store, "set_durable_fence"):
            self._store.set_durable_fence(durable_segment)
        run_id = UUID(str(runtime_state.run_id))
        plan = await self._store.get_by_run(run_id)
        target = interaction_from_context(runtime_state.continuation.get("paused_context"))
        if target is not None and target.requester.stage in {"agent", "planner"} and plan is None:
            raise ValueError("Saved interaction plan no longer exists")
        plan_created = plan is None
        resumed_task_id: Optional[str] = None
        continuation = runtime_state.continuation if isinstance(runtime_state.continuation, dict) else {}
        timer_resume: dict[str, Any] | None = (
            {key: continuation[key] for key in ("pause_id", "planned_wake_at", "actual_wake_at")
             if continuation.get(key) is not None}
            if durable_runtime and continuation.get("resume_action") == "timer_elapsed" else None
        )
        timer_checkpoint: dict[str, Any] | None = None
        timer_pause_count = 0
        if plan is None and timer_resume is not None:
            raise ValueError("timer continuation references a missing plan")
        if plan is not None and plan.status == "waiting_timer":
            if timer_resume is None:
                raise ValueError("timer pause requires a trusted durable timer continuation")
            if not all(timer_resume.get(key) for key in ("pause_id", "planned_wake_at", "actual_wake_at")):
                raise ValueError("timer continuation is missing its pause identity or wake timestamps")
        if plan is not None and timer_resume is not None:
            if durable_segment is not None:
                await durable_segment.fence()
            timer_snapshot = await self._store.snapshot(plan.id)
            timer_pause_count = sum(1 for item in timer_snapshot.get("pauses", []) if item.get("kind") == "timer")
            timer_pause = next((item for item in timer_snapshot.get("pauses", [])
                                if item.get("id") == timer_resume["pause_id"] and item.get("kind") == "timer"), None)
            if timer_pause is None:
                raise ValueError("timer continuation does not match a saved timer pause")
            payload = timer_pause.get("payload") if isinstance(timer_pause.get("payload"), dict) else {}
            paused_sequence = int(payload.get("paused_iteration_sequence") or 0)
            current_sequence = max((int(item.get("sequence") or 0) for item in timer_snapshot.get("iterations", [])), default=0)
            if current_sequence > paused_sequence:
                if plan.status == "waiting_timer":
                    raise ValueError("timer plan advanced before its pause was resumed")
                # A prior delivery already consumed the timer and persisted a
                # newer planner iteration; continue from the saved graph.
                timer_resume = None
            else:
                timer_checkpoint = payload.get("checkpoint") if isinstance(payload.get("checkpoint"), dict) else None
                await self._store.resume_timer(
                    plan.id, timer_resume["pause_id"],
                    planned_wake_at=timer_resume["planned_wake_at"],
                    actual_wake_at=timer_resume["actual_wake_at"], commit=False,
                )
        if plan is None:
            plan = await self._store.create(
                goal=runtime_state.goal,
                root_run_id=run_id,
                tenant_id=tenant_id,
                chat_id=UUID(request.chat_id) if request.chat_id else None,
                scope_context=dict(ctx.extra.get("project_context") or {}).get("scope_context") or {},
                memory_context=list(planner_memory_context or []),
            )
        else:
            saved = await self._store.snapshot(plan.id)
            timer_pause_count = sum(1 for item in saved.get("pauses", []) if item.get("kind") == "timer")
            if saved.get("iterations") and not saved.get("scope_context"):
                raise ValueError("scope_context_missing")
            if planner_memory_context is not None:
                await self._store.refresh_shared_facts(plan.id, planner_memory_context)
                saved = await self._store.snapshot(plan.id)
            if "memory_context" in saved:
                planner_memory_context = list(saved["memory_context"] or [])
            if saved.get("scope_context"):
                ctx.extra["effective_scope_context"] = dict(saved["scope_context"])
                selected = saved["scope_context"].get("selected") or []
                saved_project_context = next((item for item in saved.get("memory_context") or []
                                              if item.get("type") == "project_context"), {})
                ctx.extra["project_context"] = {
                    **dict(saved_project_context),
                    "scope_context": dict(saved["scope_context"]),
                    "effective_scope_keys": [row.get("key") for row in selected if isinstance(row, dict)],
                    "effective_project_keys": [], "effective_team_keys": [],
                    "scope_ceiling_keys": list(saved["scope_context"].get("ceiling_keys") or []),
                }
                ctx.extra["memory_search_scope_keys"] = list(saved["scope_context"].get("keys") or [])
                ctx.extra["memory_execution_context"] = memory_execution_context(
                    ctx.extra["memory_search_scope_keys"], revision=int(saved["scope_context"].get("revision") or 0),
                )
        if plan_created:
            yield PhasedEvent(
                RuntimeEvent.plan_lifecycle(
                    RuntimeEventType.PLAN_CREATED,
                    plan_id=str(plan.id),
                    parent_entity_type="run",
                    parent_entity_id=str(run_id),
                    status=str(plan.status),
                ),
                OrchestrationPhase.PLANNER,
            )
        if plan.status == "waiting_input":
            interaction = interaction_from_context(continuation.get("paused_context"))
            if interaction is not None:
                if str(plan.id) != interaction.requester.plan_id or "interaction_response" not in continuation:
                    raise ValueError("interaction does not match the saved plan checkpoint")
                if durable_segment is not None:
                    await durable_segment.fence()
                await self._store.resume_interaction(
                    plan.id, interaction.id, continuation["interaction_response"],
                    commit=not durable_runtime, durable=durable_runtime,
                )
                if not (interaction.operation and continuation["interaction_response"] is False):
                    resumed_task_id = interaction.requester.task_id
            else:
                paused_action = continuation.get("paused_action") if isinstance(continuation.get("paused_action"), dict) else {}
                paused_context = continuation.get("paused_context") if isinstance(continuation.get("paused_context"), dict) else {}
                task_id = str(paused_context.get("task_id") or paused_action.get("task_id") or "").strip()
                fingerprint = RuntimeHitlProtocolService.extract_operation_fingerprint(paused_action, paused_context)
                resume_action = str(continuation.get("resume_action") or "").lower()
                if resume_action not in {"confirm", "cancel"} or not task_id or not fingerprint:
                    raise ValueError("paused runtime run requires an explicit matching confirmation")
                if resume_action == "confirm":
                    await self._store.resume_confirmation(plan.id, task_id, fingerprint)
                    resumed_task_id = task_id
                else:
                    await self._store.reject_confirmation(plan.id, task_id, fingerprint)
        effective_runtime_limits = dict(runtime_limits or {})
        task_attempts_limit = effective_runtime_limits.get("task_attempts")
        planner_entity_id = str(orchestrator_id or run_id)
        budget_registry = ctx.extra.get("runtime_budget_registry")
        budget_resolver = ctx.extra.get("runtime_budget_resolver")
        planner_limits = ctx.extra.get("planner_phase_limits")
        if budget_registry is not None:
            if planner_limits is None and budget_resolver is not None:
                planner_limits = await budget_resolver.resolve_orchestrator(
                    "planner", request.sandbox_overrides,
                )
            budget_registry.register(
                entity_type="orchestrator",
                entity_id=planner_entity_id,
                parent_entity_id=str(run_id),
                role="planner",
                limits=planner_limits,
            )
        planner_kwargs = {
            "chat_id": UUID(request.chat_id) if request.chat_id else None,
            "tenant_id": tenant_id,
            "user_id": user_id,
            "sandbox_overrides": request.sandbox_overrides,
            "runtime_state": runtime_state,
            "messages": request.messages,
            "ctx": ctx,
            "a2a_launch": ctx.extra.get("a2a_launch"),
            "platform_config": platform_config,
            "model": request.model,
            "planner_rbac_audit": dict(planner_rbac_audit or {}),
            "planner_memory_context": list(planner_memory_context or []),
            "scope_context": dict(ctx.extra.get("project_context") or {}).get("scope_context") or {},
            "task_brief": dict(task_brief or {}),
            "durable_memory_snapshot": durable_memory_snapshot,
            "runtime_limits": effective_runtime_limits,
            "budget_registry": budget_registry,
            "budget_resolver": budget_resolver,
            "planner_budget_entity_id": planner_entity_id,
            "timer_enabled": durable_runtime,
            "timer_resume": timer_resume,
            "timer_checkpoint": timer_checkpoint,
            "durable_timezone": request.continuation_meta.get("durable_timezone"),
            "timer_min_delay_seconds": request.continuation_meta.get("timer_min_delay_seconds", 60),
            "timer_max_horizon_seconds": request.continuation_meta.get("timer_max_horizon_seconds", 2_592_000),
            "timer_pause_count": timer_pause_count,
            "timer_pause_limit": request.continuation_meta.get("timer_pause_limit", 100),
        }
        configured_wall_time_ms = getattr(planner_limits, "wall_time_ms", None)
        planner_wall_time_ms = (
            None if configured_wall_time_ms is None else max(
                0, configured_wall_time_ms - int((asyncio.get_running_loop().time() - phase_started_at) * 1000),
            )
        )
        if resumed_task_id:
            resume_snapshot = await self._store.snapshot(plan.id)
            resumed_task = dict(resume_snapshot.get("tasks") or {}).get(resumed_task_id, {})
            yield PhasedEvent(
                RuntimeEvent.task_lifecycle(
                    RuntimeEventType.TASK_RESUMED,
                    plan_id=str(plan.id),
                    task_id=resumed_task_id,
                    task_entity_id=runtime_task_id(str(plan.id), resumed_task_id),
                    iteration_id=str(resumed_task.get("iteration_id") or "") or None,
                ),
                OrchestrationPhase.PLANNER,
            )
        try:
            async for event in iter_with_phase_deadline(self._orchestrator.run(
                plan_id=plan.id,
                goal=plan.goal,
                available_agents=available_agents,
                available_artifacts=[
                    item.model_dump(mode="json")
                    for item in runtime_state.attachment_contexts
                    if item.ref.artifact_id not in runtime_state.deleted_artifact_ids
                ],
                max_steps=self._max_steps,
                max_task_executions=(
                    task_attempts_limit
                    if isinstance(task_attempts_limit, int) and task_attempts_limit > 0
                    else None
                ),
                planner_kwargs=planner_kwargs,
            ), planner_wall_time_ms):
                runtime_event = event.to_runtime_event()
                if runtime_event.type == RuntimeEventType.PLANNER_ITERATION_START:
                    open_iteration = {
                        "iteration_id": str(runtime_event.data.get("entity_id") or ""),
                        "iteration": int(runtime_event.data.get("iteration") or 0),
                        "iteration_type": str(runtime_event.data.get("iteration_type") or "decision"),
                    }
                elif runtime_event.type == RuntimeEventType.PLANNER_ITERATION_END:
                    open_iteration = None
                if runtime_event.type == RuntimeEventType.ERROR and runtime_event.data.get("error_code") == "llm_context_window_exceeded":
                    runtime_state.final_error = str(runtime_event.data.get("user_message") or runtime_event.data.get("error"))
                if runtime_event.type == RuntimeEventType.ERROR:
                    # The stage still owns a finalization attempt. Do not close
                    # the user stream on an intermediate execution error.
                    runtime_event = RuntimeEvent.status("execution_interrupted",
                        error_code=runtime_event.data.get("error_code"),
                        parent_entity_type="run", parent_entity_id=str(runtime_state.run_id))
                if runtime_event.type == RuntimeEventType.STATUS and runtime_event.data.get("stage") == "timer_paused":
                    timer_context = {key: runtime_event.data.get(key) for key in (
                        "pause_id", "wake_at", "reason", "user_update", "checkpoint") if runtime_event.data.get(key) is not None}
                if isinstance(runtime_event.data.get("interaction"), dict):
                    confirmation_context = dict(runtime_event.data)
                if runtime_event.type == RuntimeEventType.WAITING_INPUT:
                    pause_question = str(runtime_event.data.get("question") or "").strip() or None
                elif runtime_event.type == RuntimeEventType.CONFIRMATION_REQUIRED:
                    pause_message = str(
                        runtime_event.data.get("message") or runtime_event.data.get("summary") or ""
                    ).strip() or None
                    confirmation_context = dict(runtime_event.data or {})
                phase = event.get("phase")
                try:
                    event_phase = OrchestrationPhase(str(phase)) if phase else OrchestrationPhase.PLANNER
                except ValueError:
                    event_phase = OrchestrationPhase.PLANNER
                yield PhasedEvent(runtime_event, event_phase)
                if runtime_event.type == RuntimeEventType.PLANNER_ITERATION_START and planner_rbac_audit:
                    yield PhasedEvent(
                        RuntimeEvent(RuntimeEventType.RBAC_SNAPSHOT, {
                            "entity_type": "planner_iteration",
                            "entity_id": runtime_event.data["entity_id"],
                            "parent_entity_type": "orchestrator",
                            "parent_entity_id": runtime_event.data["parent_entity_id"],
                            "rbac": dict(planner_rbac_audit),
                        }),
                        OrchestrationPhase.PLANNER,
                    )
        except asyncio.CancelledError:
            if not durable_runtime:
                await self._store.cancel_plan(plan.id, reason="orchestrator_cancelled")
            if open_iteration and open_iteration.get("iteration_id"):
                yield PhasedEvent(RuntimeEvent.planner_iteration_end(
                    iteration_id=open_iteration["iteration_id"],
                    orchestrator_id=str(orchestrator_id or plan.id),
                    iteration=int(open_iteration.get("iteration") or 0),
                    iteration_type=str(open_iteration.get("iteration_type") or "decision"),
                    status="cancelled",
                ), OrchestrationPhase.PLANNER)
            yield PhasedEvent(RuntimeEvent.orchestrator_end(
                orchestrator_id=str(orchestrator_id or plan.id),
                run_id=str(run_id), status="cancelled",
            ), OrchestrationPhase.PLANNER)
            raise
        except TimeoutError:
            await self._store.mark_failed(
                plan.id, "planner_phase_timeout", "Planner exceeded its configured phase time limit",
            )
        except Exception as exc:
            await self._store.mark_failed(plan.id, "runtime_execution_failed", str(exc))
        snapshot = await self._store.snapshot(plan.id)
        status = str(snapshot["status"])
        if status == "failed":
            failure = snapshot.get("last_failure") or {}
            async for event in stream_partial_answer(
                synthesizer=self._orchestrator.synthesizer, plan=snapshot,
                runtime_state=runtime_state,
                failure_code=f"{failure.get('code') or 'runtime_execution_failed'} {failure.get('message') or ''}",
                planner_kwargs={**planner_kwargs, "logging_level": self._orchestrator.logging_level},
            ):
                yield PhasedEvent(event, OrchestrationPhase.SYNTHESIS)
            # Delivering a partial answer does not change execution success.
            # The pipeline and chat persistence must retain the failed outcome.
        if status == "completed":
            self.outcome = GraphPlanningOutcome(
                kind=GraphPlanningOutcomeKind.COMPLETED,
                stop_reason=PipelineStopReason.COMPLETED,
            )
        elif status == "waiting_input":
            active_interaction = interaction_from_context(confirmation_context)
            is_confirmation = active_interaction.reason == "waiting_confirmation" if active_interaction else confirmation_context is not None
            self.outcome = GraphPlanningOutcome(
                kind=GraphPlanningOutcomeKind.PAUSED,
                stop_reason=(PipelineStopReason.WAITING_CONFIRMATION if is_confirmation else PipelineStopReason.WAITING_INPUT),
                pause_question=pause_question,
                pause_message=pause_message,
                pause_context=confirmation_context,
            )
        elif status == "waiting_timer":
            self.outcome = GraphPlanningOutcome(
                kind=GraphPlanningOutcomeKind.PAUSED,
                stop_reason=PipelineStopReason.WAITING_TIMER,
                pause_message=str((timer_context or {}).get("user_update") or "") or None,
                pause_context=timer_context,
            )
        else:
            self.outcome = GraphPlanningOutcome(
                kind=GraphPlanningOutcomeKind.FAILED,
                stop_reason=PipelineStopReason.FAILED,
            )
