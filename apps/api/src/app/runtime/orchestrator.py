"""Thin execution loop for the strict iterative runtime."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Dict, Optional, Protocol
from uuid import UUID

from app.runtime.events import RuntimeEvent, RuntimeEventType
from app.adapters.interfaces.llm import LLMErrorCode, LLMProviderError
from app.runtime.entity_ids import (
    agent_execution_id, iteration_checkpoint_id, planner_iteration_id,
    runtime_attempt_id, runtime_task_id, step_id,
)
from app.runtime.orchestrator_contracts import (
    AgentTaskContract, TaskContractRef, TaskContractMode, TaskExecutionReceipt, IterationProposal, PlanRequest, PlannerContext,
    SchedulerActionKind, TaskAttemptFailure, TaskConfirmationRequired, TaskExecutionError, TaskRequest,
    FreshnessPolicy, ResponseSpec, TaskOutputSpec,
)
from app.runtime.interaction import InteractionRequired, RuntimeInteraction, InteractionQuestion, InteractionRequester, interaction_history
from app.runtime.plan_store import PlanValidationError, StaleTaskClaimError, _validate_compiled_inputs
from app.runtime.synthesis_context import SynthesisContextBuilder, SynthesisContextError
from app.runtime.phase_limits import stream_synthesis_with_deadline
from app.runtime.task_result_reducer import TaskAttemptResultReducer
from app.runtime.memory.effective_scope import EffectiveScopeContext, ScopeSelection, task_scope, scope_selection_changes
from app.runtime.memory.document_memory import DOCUMENT_MEMORY_TYPES, document_memory
from app.runtime.memory.execution_context import memory_execution_context
from app.runtime.planner.graph_planner import TimerPauseRequired


def _context_failure_event(exc: BaseException) -> Optional[RuntimeEvent]:
    """Preserve a connector's actionable context failure through planning."""
    current: Optional[BaseException] = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, LLMProviderError) and current.code == LLMErrorCode.CONTEXT_WINDOW_EXCEEDED:
            return RuntimeEvent.error(
                current.safe_message, recoverable=False, retryable=False,
                error_code=current.code.value, user_message=current.safe_message, source="llm",
            )
        current = getattr(current, "original_exception", None) or current.__cause__
    return None


def _task_memory_context(task: TaskRequest, planner_memory_context: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pass shared facts and chat references, excluding planner search memory.

    Artifact references are forwarded only when the plan explicitly names their
    opaque id; task agents must not receive the entire conversational registry.
    """
    selected: list[dict[str, Any]] = []
    task_text = json.dumps({"intent": task.intent, "instructions": task.instructions, "inputs": task.inputs}, ensure_ascii=False, default=str)
    allowed = set((task.scope_context or {}).get("keys") or [
        row.get("key") for row in (task.scope_context or {}).get("selected", []) if isinstance(row, dict)
    ])

    for entry in planner_memory_context:
        if isinstance(entry, dict) and entry.get("type") in DOCUMENT_MEMORY_TYPES:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "chat_context":
            selected.append(entry)
            continue
        raw = dict(entry)
        focus = dict(raw.get("focus") or {})
        focus.update(scope_keys=sorted(allowed), project_keys=[], team_keys=[])
        focus["scope_origins"] = {key: origin for key, origin in (focus.get("scope_origins") or {}).items() if key in allowed}
        artifacts = [
            item for item in raw.get("artifacts") or []
            if isinstance(item, dict) and str(item.get("artifact_id") or "") in task_text
        ]
        selected.append({
            "type": "chat_context",
            "revision": raw.get("revision"),
            "focus": focus,
            "active_goal": raw.get("active_goal"),
            "term_bindings": list(raw.get("term_bindings") or [])[:10],
            "artifacts": artifacts[:10],
            "open_loops": list(raw.get("open_loops") or [])[:3],
        })
    return selected


def _same_user_question(candidate: str, goal: str) -> bool:
    """Compare immutable questions while ignoring formatting-only endings."""
    terminal_punctuation = " \t\r\n.!?…。！？"
    return candidate.strip().rstrip(terminal_punctuation).strip() == goal.strip().rstrip(terminal_punctuation).strip()


class Planner(Protocol):
    async def plan(self, *, request: PlanRequest, **kwargs: Any) -> IterationProposal: ...


class TaskExecutor(Protocol):
    async def execute_attempt(self, *, request: TaskRequest, **kwargs: Any) -> TaskExecutionReceipt: ...


class OrchestratorEvent(dict):
    def to_runtime_event(self) -> RuntimeEvent:
        if self.get("type") == "_runtime_event" and isinstance(self.get("runtime_event"), RuntimeEvent):
            return self["runtime_event"]
        event_name = str(self.get("type") or "")
        plan_id = str(self.get("plan_id") or "")
        task_id = str(self.get("task_id") or "")
        iteration_id = str(self.get("iteration_id") or "") or None
        task_entity_id = str(self.get("task_entity_id") or "") or (
            runtime_task_id(plan_id, task_id) if plan_id and task_id else None
        )
        if event_name in {"iteration_created", "planner_checkpoint_completed"}:
            iteration_id = self.get("applied_iteration_id") or self.get("iteration_id")
            return RuntimeEvent.plan_lifecycle(
                RuntimeEventType.PLAN_ITERATION_APPLIED,
                plan_id=plan_id,
                parent_entity_type="planner_iteration",
                parent_entity_id=iteration_id,
                trigger=self.get("trigger"),
                iteration_id=iteration_id,
                terminal=self.get("terminal"),
                proposal=self.get("proposal"),
            )
        if event_name == "task_planned":
            return RuntimeEvent.task_lifecycle(
                RuntimeEventType.TASK_PLANNED,
                plan_id=plan_id,
                iteration_id=iteration_id,
                task_id=task_id,
                task_entity_id=task_entity_id,
                status="waiting",
                planned_order=self.get("planned_order"),
                executor=self.get("executor"),
                intent=self.get("intent"),
                instructions=self.get("instructions"),
                inputs=self.get("inputs"),
                expected_outputs=self.get("expected_outputs"),
                response_spec=self.get("response_spec"),
                protocol_version=self.get("protocol_version"),
                depends_on=self.get("depends_on"),
                depends_on_task_entity_ids=self.get("depends_on_task_entity_ids"),
                freshness_policy=self.get("freshness_policy"),
            )
        if event_name in {"checkpoint_planned", "checkpoint_decided"}:
            return RuntimeEvent.checkpoint_lifecycle(
                RuntimeEventType.CHECKPOINT_PLANNED if event_name == "checkpoint_planned" else RuntimeEventType.CHECKPOINT_DECIDED,
                checkpoint_id=str(self.get("checkpoint_id") or ""),
                plan_id=plan_id,
                iteration_id=str(iteration_id or ""),
                declared_next=self.get("declared_next"),
                effective_next=self.get("effective_next"),
                reason=self.get("reason"),
                status="waiting" if event_name == "checkpoint_planned" else "completed",
            )
        if event_name == "plan_terminal":
            status = str(self.get("status") or "")
            event_type = {
                "completed": RuntimeEventType.PLAN_COMPLETED,
                "failed": RuntimeEventType.PLAN_FAILED,
                "waiting_input": RuntimeEventType.PLAN_WAITING_INPUT,
                "waiting_timer": RuntimeEventType.PLAN_WAITING_TIMER,
            }.get(status)
            if event_type is not None:
                return RuntimeEvent.plan_lifecycle(
                    event_type,
                    plan_id=plan_id,
                    status=status,
                    error_code=(self.get("error_code") or "runtime_execution_failed") if status == "failed" else None,
                )
        if event_name == "timer_pause":
            return RuntimeEvent.status(
                "timer_paused", entity_type="plan", entity_id=plan_id,
                pause_id=self.get("pause_id"), wake_at=self.get("wake_at"),
                reason=self.get("reason"), user_update=self.get("user_update"),
                iteration_id=self.get("iteration_id"), checkpoint_id=self.get("checkpoint_id"),
            )
        if event_name in {"task_started", "task_completed", "task_needs_dependency", "task_unfulfillable"}:
            outcome = str(self.get("outcome") or "")
            lifecycle_type = {
                "needs_dependency": RuntimeEventType.TASK_NEEDS_DEPENDENCY,
                "unfulfillable": RuntimeEventType.TASK_UNFULFILLABLE,
            }.get(outcome, {
                "task_started": RuntimeEventType.TASK_STARTED,
                "task_completed": RuntimeEventType.TASK_COMPLETED,
                "task_needs_dependency": RuntimeEventType.TASK_NEEDS_DEPENDENCY,
                "task_unfulfillable": RuntimeEventType.TASK_UNFULFILLABLE,
            }[event_name])
            return RuntimeEvent.task_lifecycle(
                lifecycle_type,
                plan_id=plan_id,
                task_id=task_id,
                task_entity_id=task_entity_id,
                iteration_id=iteration_id,
                outcome=self.get("outcome"),
                attempt=self.get("attempt"),
                attempt_id=self.get("attempt_id"),
                agent_execution_id=self.get("agent_execution_id"),
                step_id=self.get("step_id"),
                reason_code=self.get("reason_code"),
                output_states=self.get("output_states"),
                diagnostics=self.get("diagnostics"),
            )
        if event_name in {"task_blocked", "task_paused", "task_resumed", "task_failed"}:
            lifecycle_type = {
                "task_blocked": RuntimeEventType.TASK_BLOCKED,
                "task_paused": RuntimeEventType.TASK_PAUSED,
                "task_resumed": RuntimeEventType.TASK_RESUMED,
                "task_failed": RuntimeEventType.TASK_FAILED,
            }[event_name]
            return RuntimeEvent.task_lifecycle(
                lifecycle_type, plan_id=plan_id, task_id=task_id,
                task_entity_id=task_entity_id, iteration_id=iteration_id,
                attempt=self.get("attempt"),
                attempt_id=self.get("attempt_id"),
                agent_execution_id=self.get("agent_execution_id"),
                step_id=self.get("step_id"),
                **({"status": self.get("status")} if self.get("status") else {}),
            )
        if event_name == "task_attempt_failed":
            error = self.get("error") if isinstance(self.get("error"), dict) else {}
            attempt = int(self.get("attempt") or 0)
            return RuntimeEvent.attempt_lifecycle(
                RuntimeEventType.ATTEMPT_FAILED,
                task_id=task_id, task_entity_id=task_entity_id,
                attempt_id=str(self.get("attempt_id") or runtime_attempt_id(str(task_entity_id), attempt)),
                plan_id=plan_id, iteration_id=iteration_id, attempt=attempt,
                agent_execution_id=self.get("agent_execution_id"), step_id=self.get("step_id"),
                error_code=error.get("code"), retryable=bool(error.get("retryable")),
                status="cancelled" if error.get("code") == "cancelled" else "failed",
            )
        if event_name in {"task_attempt_started", "task_attempt_succeeded"}:
            attempt = int(self.get("attempt") or 0)
            return RuntimeEvent.attempt_lifecycle(
                RuntimeEventType.ATTEMPT_STARTED if event_name == "task_attempt_started" else RuntimeEventType.ATTEMPT_SUCCEEDED,
                task_id=task_id, task_entity_id=task_entity_id,
                attempt_id=str(self.get("attempt_id") or runtime_attempt_id(str(task_entity_id), attempt)),
                plan_id=plan_id, iteration_id=iteration_id, attempt=attempt,
                agent_execution_id=self.get("agent_execution_id"), step_id=self.get("step_id"),
            )
        if event_name == "task_retry_scheduled":
            attempt = int(self.get("attempt") or 0)
            return RuntimeEvent.attempt_lifecycle(
                RuntimeEventType.ATTEMPT_RETRY_SCHEDULED,
                task_id=task_id, task_entity_id=task_entity_id,
                attempt_id=str(self.get("attempt_id") or runtime_attempt_id(str(task_entity_id), attempt)),
                plan_id=plan_id, iteration_id=iteration_id, attempt=attempt,
                agent_execution_id=self.get("agent_execution_id"), step_id=self.get("step_id"),
            )
        if event_name == "confirmation_required":
            payload = dict(self)
            payload.pop("type", None)
            payload.update({
                "entity_type": "task", "entity_id": task_entity_id,
                "parent_entity_type": "planner_iteration" if iteration_id else "plan",
                "parent_entity_id": iteration_id or plan_id,
                "task_entity_id": task_entity_id, "iteration_id": iteration_id,
            })
            return RuntimeEvent(RuntimeEventType.CONFIRMATION_REQUIRED, payload)
        try:
            event_type = RuntimeEventType(event_name)
        except ValueError:
            return RuntimeEvent.status("orchestrator", **dict(self))
        payload = dict(self)
        payload.pop("type", None)
        return RuntimeEvent(event_type, payload)


class GraphOrchestrator:
    """Executes typed store decisions; it never derives task state from text."""

    def __init__(self, *, store: Any, planner: Planner, executor: TaskExecutor,
                 synthesizer: Optional[Any] = None, max_attempts: int = 3,
                 retry_delay_seconds: int = 60, event_sink: Optional[Any] = None,
                 logging_level: str = "brief") -> None:
        self.store = store
        self.planner = planner
        self.executor = executor
        self.synthesizer = synthesizer
        self.max_attempts = max(1, max_attempts)
        self.retry_delay_seconds = max(1, retry_delay_seconds)
        self.event_sink = event_sink
        self.logging_level = logging_level
        self.reducer = TaskAttemptResultReducer()
        self._task_state_lock = asyncio.Lock()

    async def _execute_with_heartbeat(
        self, *, plan_id: UUID, task_id: str, attempt: int, heartbeat_seconds: float, **kwargs: Any,
    ) -> TaskExecutionReceipt:
        """Keep a claimed task live while an agent waits on an external call."""
        execution_task = asyncio.create_task(self.executor.execute_attempt(**kwargs))
        heartbeat = getattr(self.store, "heartbeat_task", None)
        try:
            while True:
                done, _ = await asyncio.wait({execution_task}, timeout=heartbeat_seconds)
                if done:
                    return execution_task.result()
                if heartbeat is not None:
                    async with self._task_state_lock:
                        await heartbeat(plan_id, task_id, expected_attempt_number=attempt)
        except BaseException:
            if not execution_task.done():
                execution_task.cancel()
                await asyncio.gather(execution_task, return_exceptions=True)
            raise

    @staticmethod
    def _iteration_graph_events(
        *, plan_id: UUID, run_id: str, iteration_id: str,
        proposal: IterationProposal,
    ) -> list[OrchestratorEvent]:
        """Materialize planner intent as stable graph entities before execution."""
        plan_key = str(plan_id)
        task_entities = {
            task.task_id: runtime_task_id(plan_key, task.task_id)
            for task in proposal.tasks
        }
        events = [
            OrchestratorEvent(
                type="task_planned",
                plan_id=plan_key,
                iteration_id=iteration_id,
                task_entity_id=task_entities[task.task_id],
                planned_order=index,
                **task.model_dump(mode="json"),
                depends_on_task_entity_ids=[
                    task_entities[dependency]
                    for dependency in task.depends_on
                    if dependency in task_entities
                ],
            )
            for index, task in enumerate(proposal.tasks)
        ]
        events.append(OrchestratorEvent(
            type="checkpoint_planned",
            plan_id=plan_key,
            iteration_id=iteration_id,
            checkpoint_id=iteration_checkpoint_id(run_id, iteration_id),
            declared_next=proposal.terminal.value,
        ))
        return events

    @staticmethod
    def _checkpoint_decision_event(
        *, plan_id: UUID, snapshot: dict[str, Any], iteration_id: str,
        effective_next: str, reason: Optional[str],
    ) -> OrchestratorEvent:
        iteration = next(
            (item for item in snapshot.get("iterations", []) if str(item.get("id")) == iteration_id),
            {},
        )
        return OrchestratorEvent(
            type="checkpoint_decided",
            plan_id=str(plan_id),
            iteration_id=iteration_id,
            checkpoint_id=iteration_checkpoint_id(str(snapshot["root_run_id"]), iteration_id),
            declared_next=iteration.get("terminal"),
            effective_next=effective_next,
            reason=reason,
        )

    async def _planner_request(self, *, plan_id: UUID, goal: str, trigger: str,
                               available_agents: list[dict[str, Any]], available_artifacts: list[dict[str, Any]],
                               planner_kwargs: Dict[str, Any]) -> PlanRequest:
        snapshot = await self.store.snapshot(plan_id)
        ledger = self._planner_ledger(snapshot)
        ledger_size = len(json.dumps(ledger, ensure_ascii=False, default=str))
        max_ledger_chars = int(planner_kwargs.get("planner_ledger_max_chars") or 160_000)
        if ledger_size > max_ledger_chars:
            ledger = self._compact_ledger(ledger, max_ledger_chars)
        from app.runtime.datastore_context import load_result_catalog, task_files
        ctx = planner_kwargs.get("ctx")
        catalog, catalog_status = await load_result_catalog(ctx=ctx, run_id=str(snapshot["root_run_id"]))
        runtime_state = planner_kwargs.get("runtime_state")
        deleted = set(getattr(runtime_state, "deleted_artifact_ids", []) or [])
        current_artifacts = [
            item.model_dump(mode="json") for item in getattr(runtime_state, "attachment_contexts", [])
            if item.ref.artifact_id not in deleted
        ] if runtime_state is not None else list(available_artifacts)
        current_artifacts.extend(task_files(
            item.get("result") for item in (snapshot.get("tasks") or {}).values()
            if isinstance(item, dict)))
        return PlanRequest(
            context=PlannerContext(goal=goal, trigger=trigger, execution_ledger=ledger,
                                   available_agents=available_agents, available_artifacts=current_artifacts,
                                   available_results=catalog, result_catalog_status=catalog_status,
                                   prior_result_inventory=dict(getattr(getattr(runtime_state, "run_context", None),
                                                                       "prior_result_inventory", {}) or {}),
                                   deleted_artifact_ids=list(deleted),
                                   memory_context=list(snapshot.get("memory_context", planner_kwargs.get("planner_memory_context")) or []),
                                   task_brief=dict(getattr(getattr(runtime_state, "run_context", None), "task_brief", {})
                                                   or planner_kwargs.get("task_brief") or {}),
                                   scope_context=dict(snapshot.get("scope_context") or planner_kwargs.get("scope_context") or {}),
                                   timer_resume=dict(planner_kwargs.get("timer_resume") or {})),
            plan_id=plan_id,
            run_id=UUID(str(snapshot["root_run_id"])),
        )

    @staticmethod
    def _compact_ledger(ledger: Dict[str, Any], max_chars: int) -> Dict[str, Any]:
        """Reduce planner detail while preserving every task's disposition."""
        if max_chars < 1:
            raise ValueError("planner ledger max_chars must be positive")

        # These lists carry the graph's state. In particular, dropping a task
        # here makes it impossible for the planner to resolve it on the next
        # iteration. Other lists are descriptive payloads and can be sampled.
        structural_lists = {
            "tasks", "iterations", "needs", "bindings", "resolutions",
            "depends_on", "replacement_task_ids", "output_keys",
        }

        def compact(value: Any, *, depth: int = 0, key: str | None = None,
                    owner_task_id: str | None = None) -> Any:
            if isinstance(value, str):
                return value if len(value) <= 1_024 else {
                    "_omitted": True, "reason": "planner_context_budget",
                    "omitted_characters": len(value), "recoverable_from_task_id": owner_task_id,
                }
            if isinstance(value, list):
                preserve_all = key in structural_lists
                selected = value if preserve_all else value[:40]
                items = [compact(item, depth=depth + 1, owner_task_id=owner_task_id) for item in selected]
                if not preserve_all and len(value) > 40:
                    items.append({"_truncated_items": len(value) - 40})
                return items
            if isinstance(value, dict):
                if depth > 8:
                    return {"_omitted": True, "reason": "depth_limit", "recoverable_from_task_id": owner_task_id}
                pairs = list(value.items())
                owner_task_id = str(value.get("task_id") or owner_task_id or "") or None
                output = {str(child_key): compact(item, depth=depth + 1, key=str(child_key),
                                                  owner_task_id=owner_task_id)
                          for child_key, item in pairs[:80]}
                if len(pairs) > 80:
                    output["_omission_manifest"] = {
                        "reason": "key_limit", "omitted_count": len(pairs) - 80,
                        "omitted_key_sample": [str(child_key) for child_key, _ in pairs[80:90]],
                        "recoverable_from_task_id": owner_task_id,
                    }
                return output
            return value

        def size(value: Dict[str, Any]) -> int:
            return len(json.dumps(value, ensure_ascii=False, default=str))

        bounded = compact(ledger)
        # The canonical planner ledger may keep a large-result pointer under
        # result.evidence, while generic compaction can replace that mapping
        # with an omission marker. Preserve the trusted runtime pointer by task
        # identity before any destructive compaction pass.
        recovery_refs: dict[str, Dict[str, Any]] = {}
        original_tasks = ledger.get("tasks", [])
        if isinstance(original_tasks, list):
            for original_task in original_tasks:
                if not isinstance(original_task, dict) or not original_task.get("task_id"):
                    continue
                original_result = original_task.get("result") if isinstance(original_task.get("result"), dict) else {}
                original_evidence = original_result.get("evidence") if isinstance(original_result.get("evidence"), dict) else {}
                original_verified = original_result.get("verified") if isinstance(original_result.get("verified"), dict) else {}
                result_ref = (original_evidence.get("task_result_ref")
                              or original_verified.get("task_result_ref")
                              or original_result.get("task_result_ref"))
                if isinstance(result_ref, dict) and result_ref.get("status") == "available" and result_ref.get("result_id"):
                    recovery_refs[str(original_task["task_id"])] = result_ref
        for task in bounded.get("tasks", []):
            if not isinstance(task, dict):
                continue
            result = task.get("result") if isinstance(task.get("result"), dict) else {}
            task_id = str(task.get("task_id") or "")
            if task_id in recovery_refs:
                evidence = result.get("evidence") if isinstance(result.get("evidence"), dict) else {}
                result["evidence"] = {**evidence, "task_result_ref": recovery_refs[task_id]}
            rendered = json.dumps(result, ensure_ascii=False, default=str)
            if '"_omitted": true' not in rendered:
                continue
            evidence = result.get("evidence") if isinstance(result.get("evidence"), dict) else {}
            result_ref = evidence.get("task_result_ref") if isinstance(evidence.get("task_result_ref"), dict) else None
            task["omission_manifest"] = {
                "recoverable_task_id": task.get("task_id"),
                "status": (result_ref or {}).get("status", "unavailable"),
                **({"result_ref": result_ref} if result_ref else {}),
            }
        if size(bounded) <= max_chars:
            return bounded

        # Large values remain available from the task-specific result catalog;
        # state exactly what was omitted so the planner cannot mistake a
        # projection for the canonical result.
        for task in bounded.get("tasks", []):
            result = task.get("result") if isinstance(task, dict) else None
            if isinstance(result, dict):
                for key in ("outputs", "structured_response", "attachments", "sources", "evidence", "receipts"):
                    if result.get(key):
                        result[key] = {"_omitted": True, "reason": "planner_context_budget",
                                       "recoverable_from_task": task.get("task_id")}
        if size(bounded) <= max_chars:
            return bounded

        # Preserve one compact record per task so resolutions remain complete.
        # Keep only result fields useful for recovery and final reporting.
        minimal_tasks = []
        iteration_ids = {str(task.get("iteration_id") or "") for task in bounded.get("tasks", [])
                         if isinstance(task, dict) and task.get("iteration_id")}
        for task in bounded.get("tasks", []):
            if not isinstance(task, dict):
                continue
            result = task.get("result") if isinstance(task.get("result"), dict) else {}
            result_summary = {
                key: result[key] for key in ("reason_code", "answer", "limitation", "completion")
                if result.get(key) is not None
            }
            evidence = result.get("evidence") if isinstance(result.get("evidence"), dict) else {}
            verified = result.get("verified") if isinstance(result.get("verified"), dict) else {}
            result_ref = (evidence.get("task_result_ref") or verified.get("task_result_ref")
                          or result.get("task_result_ref"))
            task_manifest = task.get("omission_manifest") if isinstance(task.get("omission_manifest"), dict) else {}
            result_ref = result_ref or task_manifest.get("result_ref")
            if isinstance(result_ref, dict) and result_ref.get("status") == "available" and result_ref.get("result_id"):
                result_summary["task_result_ref"] = result_ref
            minimal_tasks.append({
                key: task[key] for key in ("task_id", "status", "attempts", *( ("iteration_id",) if len(iteration_ids) > 1 else () ))
                if key in task
            } | ({"result": result_summary} if result_summary else {}) | {
                "omission_manifest": {"omitted": ["intent", "executor", "inputs", "result_details", "evidence"],
                                      "recoverable_task_id": task.get("task_id"),
                                      **({"result_ref": result_summary["task_result_ref"]}
                                         if "task_result_ref" in result_summary else {})}
            })
        bounded = {
            "plan_status": bounded.get("plan_status"),
            "iterations": bounded.get("iterations", []),
            "tasks": minimal_tasks,
            "needs": bounded.get("needs", []),
            "bindings": bounded.get("bindings", []),
            "resolutions": bounded.get("resolutions", []),
        }
        if size(bounded) > max_chars:
            raise ValueError(
                f"planner execution ledger structural state exceeds max_chars={max_chars} ({size(bounded)} chars)"
            )
        return bounded

    @staticmethod
    def _planner_ledger(snapshot: Dict[str, Any]) -> Dict[str, Any]:
        """A complete structural index. No status or failure is silently dropped."""
        from app.runtime.prompt_projections import task_result_for_prompt
        tasks = []
        for task_id, task in sorted(dict(snapshot.get("tasks") or {}).items(), key=lambda item: (item[1].get("iteration_id", ""), item[1].get("planned_order", 0), item[0])):
            result = task.get("result") if isinstance(task.get("result"), dict) else {}
            verified = result.get("verified") if isinstance(result.get("verified"), dict) else {}
            # Agent transcripts and internal telemetry are not planner context.
            # The planner receives only runtime-owned evidence metadata.
            evidence = {key: verified.get(key) for key in
                        ("receipts", "evidence", "fresh_retrieval", "task_result_ref") if key in verified}
            tasks.append({"task_id": task_id, "iteration_id": task.get("iteration_id"), "intent": task.get("intent"),
                          "executor": task.get("executor"), "instructions": task.get("instructions"), "inputs": task.get("inputs", {}),
                          "response_spec": task.get("response_spec") or task.get("contract", {}).get("response_spec", {}), "expected_outputs": task.get("expected_outputs", []), "freshness_policy": task.get("freshness_policy"),
                          "scope_context": task.get("scope_context", {}),
                          "status": task.get("status"), "depends_on": task.get("depends_on", []), "attempts": task.get("attempts", 0),
                          "result": task_result_for_prompt({"completion": result.get("completion"), "needs": result.get("needs", []), "answer": result.get("answer", result.get("description")), "structured_response": result.get("structured_response", result.get("outputs")), "diagnostics": result.get("diagnostics", []), "attachments": (result.get("attachments") or verified.get("artifacts", [])), "sources": (result.get("sources") or verified.get("sources", [])), "description": result.get("description"), "reason_code": result.get("reason_code"), "outputs": result.get("outputs", {}), "limitation": result.get("limitation"), "evidence": evidence})})
        return {"plan_status": snapshot.get("status"), "iterations": [
                    {key: value for key, value in iteration.items() if key != "synthesis_brief"}
                    for iteration in snapshot.get("iterations", [])], "tasks": tasks,
                "needs": snapshot.get("needs", []), "bindings": snapshot.get("bindings", []),
                "resolutions": snapshot.get("resolutions", [])}

    @staticmethod
    def _latest_resolutions(resolutions: list[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """One task has one current disposition: the latest iteration wins."""
        latest: Dict[str, Dict[str, Any]] = {}
        for item in resolutions:
            task_id = str(item.get("task_id") or "")
            if task_id:
                latest[task_id] = item
        return latest

    @staticmethod
    def _continuation_is_disposed(
        resolution: Dict[str, Any],
        *,
        prior_tasks: Dict[str, Dict[str, Any]],
        latest_resolutions: Dict[str, Dict[str, Any]],
    ) -> bool:
        """A continued task is closed when every replacement has a terminal disposition.

        A failed continuation can itself be reported unresolved. That must close
        the original task's ``continue_with_tasks`` resolution too; otherwise a
        valid terminal planner answer is rejected as leaving its ancestor open.
        """
        replacements = [str(item) for item in resolution.get("replacement_task_ids") or []]
        if not replacements:
            return False
        terminal_actions = {"accept_partial", "exclude_from_scope", "report_unresolved"}

        def disposed(task_id: str, visited: set[str]) -> bool:
            if task_id in visited:
                return False
            visited.add(task_id)
            if (prior_tasks.get(task_id) or {}).get("status") == "completed":
                return True
            disposition = latest_resolutions.get(task_id) or {}
            if disposition.get("action") in terminal_actions:
                return True
            if disposition.get("action") != "continue_with_tasks":
                return False
            nested = [str(item) for item in disposition.get("replacement_task_ids") or []]
            return bool(nested) and all(disposed(item, visited.copy()) for item in nested)

        return all(disposed(task_id, set()) for task_id in replacements)

    @staticmethod
    def _compile(proposal: IterationProposal, available_agents: list[dict[str, Any]], ledger: Dict[str, Any],
                 scope_context: dict[str, Any] | None = None,
                 canonical_snapshot: Dict[str, Any] | None = None) -> IterationProposal:
        agent_catalog = {str(item.get("slug") or ""): item for item in available_agents if isinstance(item, dict)}
        available = set(agent_catalog)
        unknown = sorted({task.executor for task in proposal.tasks if task.executor not in available})
        if unknown:
            raise PlanValidationError(f"planner selected unavailable executors: {unknown}")
        compiled_tasks = []
        effective_scope = EffectiveScopeContext.model_validate(scope_context or {})
        for task in proposal.tasks:
            _validate_compiled_inputs(task.model_dump(mode="python"), task.inputs)
            if scope_selection_changes(effective_scope, ScopeSelection(keys=task.scope_keys, mode=task.scope_mode)) and not task.scope_reason.strip():
                raise PlanValidationError(f"task {task.task_id} must explain its scope selection")
            try:
                task_context = task_scope(effective_scope, ScopeSelection(
                    keys=task.scope_keys, mode=task.scope_mode, rationale=task.scope_reason,
                ))
            except ValueError as exc:
                raise PlanValidationError(f"task {task.task_id} widened the turn scope") from exc
            task = task.model_copy(update={"scope_context": task_context.model_dump(mode="json")})
            agent = agent_catalog[task.executor]
            # This is a published, versioned execution capability rather
            # than a runtime-maintained list of agent names or tags.
            requires_retrieval = bool(agent.get("requires_fresh_retrieval", False))
            if task.contract.mode == TaskContractMode.DYNAMIC:
                if not bool(agent.get("supports_dynamic_contracts", True)):
                    raise PlanValidationError(f"agent {task.executor} does not support dynamic task contracts")
                compiled_tasks.append(task.model_copy(update={
                    "freshness_policy": FreshnessPolicy.REQUIRE_RETRIEVAL
                    if requires_retrieval else task.freshness_policy,
                }))
                continue
            contracts = [
                AgentTaskContract.model_validate(item)
                for item in agent.get("task_contracts") or [] if isinstance(item, dict)
            ]
            contract = next((item for item in contracts if item.contract_id == task.contract.contract_id), None)
            if contract is None:
                raise PlanValidationError(f"agent {task.executor} does not publish contract {task.contract.contract_id}")
            compiled_tasks.append(task.model_copy(update={
                "expected_outputs": contract.expected_outputs,
                "response_spec": contract.response_spec if task.response_spec == ResponseSpec() else task.response_spec,
                "freshness_policy": FreshnessPolicy.REQUIRE_RETRIEVAL
                if requires_retrieval else task.freshness_policy,
                "contract": TaskContractRef(
                    mode=TaskContractMode.REGISTERED,
                    contract_id=contract.contract_id,
                    version=contract.version,
                    contract_hash=contract.fingerprint(),
                    input_schema=contract.input_schema,
                ),
            }))
        proposal = proposal.model_copy(update={"tasks": compiled_tasks})
        prior_tasks = {str(item.get("task_id")): item for item in ledger.get("tasks", [])}
        if canonical_snapshot is not None:
            prior_tasks = {
                str(task_id): {**task, "result": task.get("result") or {}}
                for task_id, task in dict(canonical_snapshot.get("tasks") or {}).items()
            }
        need_items = {(str(item.get("task_id")), str(item.get("ref"))): item for item in ledger.get("needs", [])}
        proposed = {task.task_id: task for task in proposal.tasks}
        # Resolutions describe dispositions for tasks from the previous
        # ledger, never tasks introduced by this proposal. Providers can
        # still emit a semantically misplaced resolution after producing a
        # structurally valid proposal. It cannot affect execution and must
        # not make an otherwise executable initial iteration fail.
        current_task_resolutions = [
            resolution for resolution in proposal.resolutions
            if resolution.task_id in proposed and resolution.task_id not in prior_tasks
        ]
        if current_task_resolutions:
            proposal = proposal.model_copy(update={
                "resolutions": [
                    resolution for resolution in proposal.resolutions
                    if resolution not in current_task_resolutions
                ],
            })
        # A completed task has no open disposition left to resolve. Models
        # sometimes repeat an ``accept_partial`` resolution when moving from
        # terminal=planner to terminal=synthesis; treating that harmless
        # duplicate as a planning failure aborts an otherwise valid run.
        effective_resolutions = [
            resolution for resolution in proposal.resolutions
            if prior_tasks.get(resolution.task_id, {}).get("status") != "completed"
        ]
        if len(effective_resolutions) != len(proposal.resolutions):
            proposal = proposal.model_copy(update={"resolutions": effective_resolutions})
        for resolution in proposal.resolutions:
            prior = prior_tasks.get(resolution.task_id)
            if prior is None or prior.get("status") == "completed":
                raise PlanValidationError(f"resolution must target a prior incomplete task: {resolution.task_id}")
            prior_result = prior.get("result") or {}
            canonical_outputs = prior_result.get("outputs") if isinstance(prior_result.get("outputs"), dict) else {}
            structured = prior_result.get("structured_response")
            outputs = set(canonical_outputs) | (set(structured) if isinstance(structured, dict) else set())
            if any(key not in outputs for key in resolution.output_keys):
                raise PlanValidationError(f"resolution accepts an absent output on {resolution.task_id}")
        resolution_map = {item.task_id: item for item in proposal.resolutions}
        # A non-retryable terminal-contract error is deterministic for the
        # same task contract.  Replacing such a task with an identical task
        # only changes its id and creates a planner loop.  The planner may
        # still choose a genuinely different recovery plan or report the
        # limitation, but it cannot replay the same failed contract.
        for resolution in proposal.resolutions:
            if resolution.action.value != "continue_with_tasks":
                continue
            prior = prior_tasks[resolution.task_id]
            prior_result = prior.get("result") if isinstance(prior.get("result"), dict) else {}
            non_retryable_contract_failure = prior_result.get("reason_code") in {
                "agent_task_completion_invalid",
                "agent_task_completion_missing",
            }
            if not non_retryable_contract_failure:
                continue
            for replacement_id in resolution.replacement_task_ids:
                replacement = proposed.get(replacement_id)
                if replacement is None:
                    continue
                same_contract = (
                    replacement.response_spec.model_dump(mode="json", by_alias=True) == (prior.get("response_spec") or {"mode": "any", "description": "", "schema": {}})
                    and replacement.executor == prior.get("executor")
                    and replacement.inputs == (prior.get("inputs") or {})
                    and [item.model_dump(mode="json", by_alias=True) for item in replacement.expected_outputs]
                    == [TaskOutputSpec.model_validate(item).model_dump(mode="json", by_alias=True)
                        for item in prior.get("expected_outputs") or []]
                )
                if same_contract:
                    raise PlanValidationError(
                        f"non-retryable task contract failure cannot be retried identically: {resolution.task_id}"
                    )
        latest_resolutions = GraphOrchestrator._latest_resolutions(list(ledger.get("resolutions", [])))
        previously_resolved = {
            task_id for task_id, item in latest_resolutions.items()
            if item.get("action") in {"accept_partial", "exclude_from_scope", "report_unresolved"}
            or (
                item.get("action") == "continue_with_tasks"
                and GraphOrchestrator._continuation_is_disposed(
                    item, prior_tasks=prior_tasks, latest_resolutions=latest_resolutions,
                )
            )
        }
        unresolved = {
            task_id for task_id, task in prior_tasks.items()
            if task.get("status") != "completed" and task_id not in previously_resolved
        }
        proposed_resolutions = {item.task_id for item in proposal.resolutions}
        if missing := unresolved - proposed_resolutions:
            raise PlanValidationError(f"iteration must resolve prior incomplete tasks: {sorted(missing)}")
        bound_inputs: set[tuple[str, str]] = set()
        for binding in proposal.bindings:
            need = need_items.get((binding.need_task_id, binding.need_ref))
            if need is None:
                raise PlanValidationError("binding targets an unknown discovered need")
            producer, consumer = proposed.get(binding.producer_task_id) or prior_tasks.get(binding.producer_task_id), proposed.get(binding.consumer_task_id)
            if producer is None or consumer is None:
                raise PlanValidationError("binding producer and consumer must belong to the new iteration")
            if binding.producer_task_id in proposed and binding.producer_task_id not in consumer.depends_on:
                raise PlanValidationError("binding consumer must depend on producer")
            if isinstance(producer, dict) and producer.get("status") != "completed":
                raise PlanValidationError("prior binding producer must be completed")
            resolution = resolution_map.get(binding.need_task_id)
            if resolution is None or resolution.action.value != "continue_with_tasks":
                raise PlanValidationError("binding need task must be continued with replacement tasks")
            if binding.consumer_task_id not in resolution.replacement_task_ids:
                raise PlanValidationError("binding consumer must be a replacement for the need task")
            target = (binding.consumer_task_id, binding.consumer_input_key)
            if target in bound_inputs or binding.consumer_input_key in consumer.inputs:
                raise PlanValidationError("binding writes a duplicate consumer input")
        return proposal

    async def _invoke_planner(self, *, plan_id: UUID, goal: str, trigger: str,
                              available_agents: list[dict[str, Any]], available_artifacts: list[dict[str, Any]],
                              planner_kwargs: Dict[str, Any]) -> IterationProposal:
        request = await self._planner_request(plan_id=plan_id, goal=goal, trigger=trigger,
                                              available_agents=available_agents, available_artifacts=available_artifacts,
                                              planner_kwargs=planner_kwargs)
        iteration_number = len(request.context.execution_ledger.get("iterations", [])) + 1
        iteration_entity_id = UUID(planner_iteration_id(str(request.run_id), iteration_number))
        planner_kwargs.setdefault("event_sink", self.event_sink)
        async def persist_memory(context: list[dict[str, Any]]) -> None:
            await self.store.update_memory_context(plan_id, document_memory(context))
        paused_snapshot = await self.store.snapshot(plan_id)
        answers = interaction_history(paused_snapshot.get("pauses", []), stage="planner")

        def validate_proposal(candidate: IterationProposal) -> None:
            # Validate against full runtime-owned data, never the compacted
            # planner projection. Recheck a fresh snapshot before persistence.
            self._compile(candidate, available_agents, request.context.execution_ledger,
                          request.context.scope_context, paused_snapshot)
            if candidate.synthesis_brief and not _same_user_question(candidate.synthesis_brief.user_question, goal):
                raise PlanValidationError("synthesis brief user_question must equal the immutable plan goal")

        proposal = await self.planner.plan(
            request=request,
            planner_iteration_trace_id=str(iteration_entity_id),
            persist_memory=persist_memory,
            interaction_answers=answers,
            proposal_validator=validate_proposal,
            **planner_kwargs,
        )
        canonical_snapshot = await self.store.snapshot(plan_id)
        proposal = self._compile(proposal, available_agents, request.context.execution_ledger,
                                 request.context.scope_context, canonical_snapshot)
        if request.context.planner_search_results:
            await self.store.update_memory_context(plan_id, [*document_memory(request.context.memory_context),
                                                           *request.context.planner_search_results])
        if proposal.synthesis_brief is not None and not _same_user_question(proposal.synthesis_brief.user_question, goal):
            raise PlanValidationError("synthesis brief user_question must equal the immutable plan goal")
        await self.store.apply_iteration(plan_id, proposal, iteration_id=iteration_entity_id)
        return proposal

    async def run(self, *, plan_id: UUID, goal: str, available_agents: list[dict[str, Any]],
                  available_artifacts: Optional[list[dict[str, Any]]] = None, max_steps: int = 80,
                  max_task_executions: Optional[int] = None,
                  planner_kwargs: Optional[Dict[str, Any]] = None) -> AsyncIterator[OrchestratorEvent]:
        planner_kwargs = dict(planner_kwargs or {})
        artifacts = list(available_artifacts or [])
        async def pause_user(interaction: RuntimeInteraction, task_id: str | None = None,
                             expected_attempt_number: int | None = None) -> OrchestratorEvent:
            requester = interaction.requester.model_copy(update={"plan_id": str(plan_id), "task_id": task_id})
            interaction = interaction.model_copy(update={"requester": requester})
            durable_segment = getattr(planner_kwargs.get("ctx"), "extra", {}).get("durable_segment")
            if durable_segment is not None:
                await durable_segment.fence()
            await self.store.pause_interaction(plan_id, interaction,
                expected_attempt_number=expected_attempt_number,
                commit=planner_kwargs.get("timer_enabled") is not True)
            event_type = (RuntimeEventType.CONFIRMATION_REQUIRED if interaction.reason == "waiting_confirmation"
                          else RuntimeEventType.WAITING_INPUT)
            return OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent(event_type, {
                "entity_type": "interaction", "entity_id": interaction.id,
                "parent_entity_type": "agent_execution" if task_id else "planner_iteration",
                "parent_entity_id": requester.entity_id,
                "question": interaction.question, "message": interaction.question,
                "interaction": interaction.model_dump(mode="json"),
                **(interaction.operation or {}),
            }))
        async def pause_timer(
            exc: TimerPauseRequired, iteration_id: str, checkpoint_id: str | None = None,
        ) -> OrchestratorEvent:
            if planner_kwargs.get("timer_enabled") is not True:
                raise PlanValidationError("timer pause is only available for durable runs")
            pause_context = {**exc.payload, "checkpoint": exc.checkpoint}
            durable_segment = getattr(planner_kwargs.get("ctx"), "extra", {}).get("durable_segment")
            if durable_segment is not None:
                await durable_segment.fence()
            pause_id = await self.store.pause_timer(plan_id, pause_context, commit=False)
            return OrchestratorEvent(type="timer_pause", plan_id=str(plan_id), pause_id=pause_id,
                                     wake_at=exc.payload["wake_at"], reason=exc.payload["reason"],
                                     user_update=exc.payload.get("user_update"), checkpoint=exc.checkpoint,
                                     iteration_id=iteration_id, checkpoint_id=checkpoint_id)
        async def fail(code: str, exc: BaseException | str) -> None:
            await self.store.mark_failed(plan_id, code, str(exc))
        runtime_limits = planner_kwargs.get("runtime_limits") if isinstance(planner_kwargs.get("runtime_limits"), dict) else {}
        wall_time_ms = runtime_limits.get("wall_time_ms")
        try:
            lease_seconds = max(300, int(wall_time_ms or 0) // 1000 + 60)
        except (TypeError, ValueError):
            lease_seconds = 360
        await self.store.recover_stale_claims(
            plan_id,
            stale_before=datetime.now(timezone.utc) - timedelta(seconds=lease_seconds),
        )
        snapshot = await self.store.snapshot(plan_id)
        if snapshot.get("status") not in {"draft", "active"}:
            # A terminal plan is immutable.  In particular, a failed initial
            # planner call leaves no iteration, which previously made a later
            # delivery invoke the planner again and resurrect the plan.
            yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status=str(snapshot.get("status") or "failed"))
            return
        if not snapshot.get("iterations"):
            planner_parent = str(planner_kwargs.get("planner_budget_entity_id") or snapshot["root_run_id"])
            trace_iteration_id = planner_iteration_id(str(snapshot["root_run_id"]), 1)
            yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.planner_iteration_start(
                iteration_id=trace_iteration_id, orchestrator_id=planner_parent, iteration=1,
            ))
            try:
                initial_trigger = "timer_elapsed" if planner_kwargs.get("timer_resume") else "initial"
                proposal = await self._invoke_planner(plan_id=plan_id, goal=goal, trigger=initial_trigger, available_agents=available_agents,
                                                      available_artifacts=artifacts, planner_kwargs=planner_kwargs)
                applied_snapshot = await self.store.snapshot(plan_id)
                applied_iteration_id = str(applied_snapshot["iterations"][-1]["id"])
                yield OrchestratorEvent(type="iteration_created", plan_id=str(plan_id), trigger="initial", terminal=proposal.terminal.value,
                                        iteration_id=applied_iteration_id, proposal=proposal.model_dump(mode="json"))
                for graph_event in self._iteration_graph_events(
                    plan_id=plan_id, run_id=str(applied_snapshot["root_run_id"]),
                    iteration_id=applied_iteration_id, proposal=proposal,
                ):
                    yield graph_event
            except InteractionRequired as exc:
                yield await pause_user(exc.interaction)
                yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="waiting_input")
                return
            except TimerPauseRequired as exc:
                yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.planner_iteration_end(
                    iteration_id=trace_iteration_id, orchestrator_id=planner_parent, iteration=1,
                    status="paused", outcome="waiting_timer"))
                yield await pause_timer(exc, trace_iteration_id)
                yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="waiting_timer")
                return
            except Exception as exc:
                # Another delivery may have won the initial apply race.  It
                # is not a planner failure and must never fail its live plan.
                current = await self.store.snapshot(plan_id)
                if isinstance(exc, PlanValidationError) and current.get("iterations"):
                    yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="waiting_retry", reason="claimed_by_other_worker")
                    return
                if isinstance(exc, PlanValidationError):
                    failure_code = (
                        "synthesis_question_mismatch"
                        if str(exc) == "synthesis brief user_question must equal the immutable plan goal"
                        else "proposal_validation_failed"
                    )
                else:
                    failure_code = "planner_execution_failed"
                yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.planner_iteration_end(
                    iteration_id=trace_iteration_id, orchestrator_id=planner_parent, iteration=1,
                    status="failed", failure_code=failure_code,
                ))
                context_failure = _context_failure_event(exc)
                if context_failure is not None:
                    yield OrchestratorEvent(type="_runtime_event", runtime_event=context_failure)
                await fail("initial_planning_failed", exc)
                yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="failed", error_code="initial_planning_failed")
                return
        # ``max_steps`` is the iteration budget. Task count is deliberately
        # independent: a large valid iteration must not be mistaken for a loop.
        scheduler_action_limit = max(1, int(planner_kwargs.get("scheduler_action_limit") or max_steps * 100))
        for _ in range(scheduler_action_limit):
            before_decision = await self.store.snapshot(plan_id)
            decision = await self.store.next_decision(plan_id)
            after_decision = await self.store.snapshot(plan_id)
            for changed_task_id, changed_task in dict(after_decision.get("tasks") or {}).items():
                previous = dict(before_decision.get("tasks") or {}).get(changed_task_id, {})
                if previous.get("status") != "blocked" and changed_task.get("status") == "blocked":
                    changed_iteration_id = str(changed_task.get("iteration_id") or "")
                    yield OrchestratorEvent(
                        type="task_blocked", plan_id=str(plan_id), task_id=changed_task_id,
                        iteration_id=changed_iteration_id,
                        task_entity_id=runtime_task_id(str(plan_id), changed_task_id),
                    )
            if decision.kind == SchedulerActionKind.TERMINAL:
                yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status=decision.reason)
                return
            if decision.kind == SchedulerActionKind.WAIT_INPUT:
                yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="waiting_input")
                return
            if decision.kind == SchedulerActionKind.WAIT_RETRY:
                if decision.retry_at:
                    retry_at = datetime.fromisoformat(decision.retry_at)
                    delay = max(0, (retry_at - datetime.now(timezone.utc)).total_seconds())
                    if delay:
                        await asyncio.sleep(min(delay, 30))
                    continue
                yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="waiting_checkpoint")
                return
            if decision.kind == SchedulerActionKind.INVOKE_PLANNER:
                current_snapshot = await self.store.snapshot(plan_id)
                iteration_count = len(current_snapshot.get("iterations", []))
                if iteration_count >= max_steps:
                    active_iteration = next(
                        (item for item in current_snapshot.get("iterations", []) if str(item.get("id")) == str(decision.iteration_id)),
                        {},
                    )
                    yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.planner_iteration_end(
                        iteration_id=str(decision.iteration_id),
                        orchestrator_id=str(planner_kwargs.get("planner_budget_entity_id") or current_snapshot["root_run_id"]),
                        iteration=int(active_iteration.get("sequence") or iteration_count),
                        status="failed", outcome="iteration_limit_exceeded",
                        checkpoint_id=iteration_checkpoint_id(
                            str(current_snapshot["root_run_id"]), str(decision.iteration_id),
                        ),
                    ))
                    await fail("iteration_limit_exceeded", "Planner iteration limit exceeded")
                    yield OrchestratorEvent(
                        type="plan_terminal", plan_id=str(plan_id), status="failed",
                        error_code="iteration_limit_exceeded",
                    )
                    return
                yield self._checkpoint_decision_event(
                    plan_id=plan_id, snapshot=current_snapshot,
                    iteration_id=str(decision.iteration_id), effective_next="planner",
                    reason=decision.reason,
                )
                active_iteration = next(
                    item for item in current_snapshot.get("iterations", [])
                    if str(item.get("id")) == str(decision.iteration_id)
                )
                yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.planner_iteration_end(
                    iteration_id=str(decision.iteration_id),
                    orchestrator_id=str(planner_kwargs.get("planner_budget_entity_id") or current_snapshot["root_run_id"]),
                    iteration=int(active_iteration.get("sequence") or iteration_count),
                    status="completed", outcome="planner", reason=decision.reason,
                    checkpoint_id=iteration_checkpoint_id(
                        str(current_snapshot["root_run_id"]), str(decision.iteration_id),
                    ),
                ))
                try:
                    await self.store.claim_checkpoint(plan_id, decision.kind)
                except PlanValidationError:
                    yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="waiting_retry", reason="claimed_by_other_worker")
                    return
                next_iteration_number = len(current_snapshot.get("iterations", [])) + 1
                planner_parent = str(planner_kwargs.get("planner_budget_entity_id") or current_snapshot["root_run_id"])
                trace_iteration_id = planner_iteration_id(str(current_snapshot["root_run_id"]), next_iteration_number)
                yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.planner_iteration_start(
                    iteration_id=trace_iteration_id, orchestrator_id=planner_parent, iteration=next_iteration_number,
                ))
                try:
                    planner_trigger = "timer_elapsed" if planner_kwargs.get("timer_resume") else (decision.reason or "planner_checkpoint")
                    proposal = await self._invoke_planner(plan_id=plan_id, goal=goal, trigger=planner_trigger,
                                                          available_agents=available_agents, available_artifacts=artifacts, planner_kwargs=planner_kwargs)
                    applied_snapshot = await self.store.snapshot(plan_id)
                    applied_iteration_id = str(applied_snapshot["iterations"][-1]["id"])
                    yield OrchestratorEvent(type="planner_checkpoint_completed", plan_id=str(plan_id), iteration_id=decision.iteration_id,
                                            trigger=decision.reason, terminal=proposal.terminal.value,
                                            applied_iteration_id=applied_iteration_id, proposal=proposal.model_dump(mode="json"))
                    for graph_event in self._iteration_graph_events(
                        plan_id=plan_id, run_id=str(applied_snapshot["root_run_id"]),
                        iteration_id=applied_iteration_id, proposal=proposal,
                    ):
                        yield graph_event
                    continue
                except TimerPauseRequired as exc:
                    yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.planner_iteration_end(
                        iteration_id=trace_iteration_id, orchestrator_id=planner_parent,
                        iteration=next_iteration_number, status="paused", outcome="waiting_timer"))
                    yield await pause_timer(
                        exc, trace_iteration_id,
                        iteration_checkpoint_id(str(current_snapshot["root_run_id"]), str(decision.iteration_id)),
                    )
                    yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="waiting_timer")
                    return
                except InteractionRequired as exc:
                    yield await pause_user(exc.interaction)
                    yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="waiting_input")
                    return
                except Exception as exc:
                    yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.planner_iteration_end(
                        iteration_id=trace_iteration_id, orchestrator_id=planner_parent, iteration=next_iteration_number, status="failed",
                    ))
                    context_failure = _context_failure_event(exc)
                    if context_failure is not None:
                        yield OrchestratorEvent(type="_runtime_event", runtime_event=context_failure)
                    await fail("planner_checkpoint_failed", exc)
                    yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="failed", error_code="planner_checkpoint_failed")
                    return
            if decision.kind == SchedulerActionKind.INVOKE_SYNTHESIS:
                synthesis_snapshot = await self.store.snapshot(plan_id)
                yield self._checkpoint_decision_event(
                    plan_id=plan_id, snapshot=synthesis_snapshot,
                    iteration_id=str(decision.iteration_id), effective_next="synthesis",
                    reason=decision.reason,
                )
                active_iteration = next(
                    item for item in synthesis_snapshot.get("iterations", [])
                    if str(item.get("id")) == str(decision.iteration_id)
                )
                yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.planner_iteration_end(
                    iteration_id=str(decision.iteration_id),
                    orchestrator_id=str(planner_kwargs.get("planner_budget_entity_id") or synthesis_snapshot["root_run_id"]),
                    iteration=int(active_iteration.get("sequence") or 1),
                    status="completed", outcome="synthesis", reason=decision.reason,
                    checkpoint_id=iteration_checkpoint_id(
                        str(synthesis_snapshot["root_run_id"]), str(decision.iteration_id),
                    ),
                ))
                if self.synthesizer is None:
                    await fail("synthesizer_missing", "terminal synthesis executor is not configured")
                    yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="failed", error_code="synthesizer_missing")
                    return
                try:
                    iteration = await self.store.claim_checkpoint(plan_id, decision.kind)
                except PlanValidationError:
                    yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="waiting_retry", reason="claimed_by_other_worker")
                    return
                try:
                    context_limit = int(planner_kwargs.get("synthesis_context_max_chars") or 120_000)
                    runtime_state = planner_kwargs.get("runtime_state")
                    synthesis_snapshot = await self.store.snapshot(plan_id)
                    synthesis_iteration = next(
                        (item for item in synthesis_snapshot.get("iterations", [])
                         if str(item.get("id")) == str(iteration.id if hasattr(iteration, "id") else iteration["id"])),
                        {},
                    )
                    synthesis_brief = synthesis_iteration.get("synthesis_brief") or {}
                    run_context = None
                    if getattr(runtime_state, "run_context", None) is not None:
                        run_context = runtime_state.run_context.projection(
                            scope_keys=list((planner_kwargs.get("scope_context") or {}).get("keys") or []),
                            evidence_refs=synthesis_brief.get("evidence_refs") or [],
                            message_refs=synthesis_brief.get("message_refs") or [],
                        )
                    context = SynthesisContextBuilder(max_chars=context_limit).build(
                        plan=synthesis_snapshot,
                        iteration_id=str(iteration.id if hasattr(iteration, "id") else iteration["id"]),
                        deleted_artifact_ids=list(getattr(runtime_state, "deleted_artifact_ids", []) or []),
                        run_context=run_context,
                        runtime_limitations=[
                            {"message": item["message"]}
                            for item in getattr(runtime_state, "execution_limitations", []) if item.get("message")
                        ],
                    )
                except (TypeError, ValueError, SynthesisContextError) as exc:
                    await fail("synthesis_context_invalid", exc)
                    yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="failed", error_code="synthesis_context_invalid")
                    return
                snapshot = await self.store.snapshot(plan_id)
                try:
                    async for event in stream_synthesis_with_deadline(
                        self.synthesizer,
                        runtime_state=runtime_state, run_id=UUID(str(snapshot["root_run_id"])),
                        synthesis_context=context, ctx=planner_kwargs.get("ctx"),
                        model=planner_kwargs.get("model"), platform_config=planner_kwargs.get("platform_config"),
                        logging_level=self.logging_level,
                        sandbox_overrides=planner_kwargs.get("sandbox_overrides"),
                        budget_registry=planner_kwargs.get("budget_registry"),
                        budget_resolver=planner_kwargs.get("budget_resolver"),
                    ):
                        yield OrchestratorEvent(type="_runtime_event", runtime_event=event)
                except TimeoutError as exc:
                    await fail("synthesizer_phase_timeout", exc)
                    yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="failed", error_code="synthesizer_phase_timeout")
                    return
                except Exception as exc:
                    await fail("synthesis_failed", exc)
                    yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="failed", error_code="synthesis_failed")
                    return
                if not getattr(runtime_state, "final_answer", None):
                    await fail("synthesis_failed", "synthesis did not produce a final answer")
                    yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="failed", error_code="synthesis_failed")
                    return
                durable_segment = getattr(planner_kwargs.get("ctx"), "extra", {}).get("durable_segment")
                if durable_segment is None:
                    await self.store.complete_synthesis(plan_id)
                else:
                    await durable_segment.fence()
                    await self.store.complete_synthesis(plan_id, commit=False)
                yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="completed")
                return
            if decision.kind == SchedulerActionKind.EXECUTE_TASK:
                if max_task_executions is not None:
                    current = await self.store.snapshot(plan_id)
                    attempts_used = sum(
                        int(task.get("attempts") or 0)
                        for task in dict(current.get("tasks") or {}).values()
                    )
                    if attempts_used >= max_task_executions:
                        await fail("task_execution_limit_exceeded", "Task execution limit exceeded")
                        yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="failed", error_code="task_execution_limit_exceeded")
                        return
                try:
                    task = await self.store.claim_task(plan_id, decision.task_id)
                except PlanValidationError:
                    yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="waiting_retry", reason="claimed_by_other_worker")
                    return
                task_id = task.task_id if hasattr(task, "task_id") else task["task_id"]
                attempt = task.attempts if hasattr(task, "attempts") else task["attempts"]
                iteration_id = str(task.iteration_id if hasattr(task, "iteration_id") else task["iteration_id"])
                planned_order = int(task.planned_order if hasattr(task, "planned_order") else task.get("planned_order", 0))
                task_entity_id = runtime_task_id(str(plan_id), task_id)
                current_attempt_id = runtime_attempt_id(task_entity_id, attempt)
                execution_id = agent_execution_id(iteration_id, task_id, attempt)
                current_step_id = step_id(iteration_id, planned_order + 1, f"{task_id}:{attempt}")
                trace_links = {
                    "iteration_id": iteration_id,
                    "task_entity_id": task_entity_id,
                    "attempt_id": current_attempt_id,
                    "agent_execution_id": execution_id,
                    "step_id": current_step_id,
                }
                try:
                    await self.store.link_attempt_execution(
                        plan_id, task_id, UUID(execution_id), expected_attempt_number=attempt,
                    )
                except StaleTaskClaimError:
                    yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id),
                                            status="waiting_retry", reason="task_claim_superseded")
                    return
                yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.step_start(
                    step_id=current_step_id, iteration_id=iteration_id, kind="agent_task",
                    title=(task.intent if hasattr(task, "intent") else task.get("intent")),
                    objective=(task.instructions if hasattr(task, "instructions") else task.get("instructions")),
                    plan_id=str(plan_id), task_id=task_id, task_entity_id=task_entity_id,
                    attempt=attempt, attempt_id=current_attempt_id, agent_execution_id=execution_id,
                ))
                yield OrchestratorEvent(type="task_started", plan_id=str(plan_id), task_id=task_id, attempt=attempt, **trace_links)
                yield OrchestratorEvent(type="task_attempt_started", plan_id=str(plan_id), task_id=task_id, attempt=attempt, **trace_links)
                task_executor = task.executor if hasattr(task, "executor") else task.get("executor")
                task_intent = task.intent if hasattr(task, "intent") else task.get("intent")
                a2a_launch = planner_kwargs.get("a2a_launch")
                launch_fields = dict(a2a_launch) if isinstance(a2a_launch, dict) else {}
                yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.agent_start(
                    agent_execution_id=execution_id,
                    parent_entity_type="step",
                    parent_entity_id=current_step_id,
                    agent_slug=str(task_executor or "agent"),
                    task_title=str(task_intent or task_id),
                    plan_id=str(plan_id), iteration_id=iteration_id,
                    task_entity_id=task_entity_id, attempt_id=current_attempt_id,
                    step_id=current_step_id,
                    task_id=task_id,
                    attempt=attempt,
                    **launch_fields,
                ))
                try:
                    request = TaskRequest.model_validate(await self.store.task_request(
                        plan_id, task_id, expected_attempt_number=attempt,
                    ))
                    plan_snapshot = await self.store.snapshot(plan_id)
                    context_items = list(plan_snapshot.get("memory_context", planner_kwargs.get("planner_memory_context")) or [])
                    request = request.model_copy(update={
                        "memory_context": _task_memory_context(
                            request, context_items,
                        ) + document_memory(request.memory_context),
                    })
                    yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.status(
                        "task_scope_resolved", plan_id=str(plan_id), task_id=task_id,
                        scope_context=request.scope_context,
                    ))
                    task_kwargs = dict(planner_kwargs)
                    async def persist_task_memory(context: list[dict[str, Any]]) -> None:
                        async with self._task_state_lock:
                            await self.store.update_task_memory(
                                plan_id, task_id, context, expected_attempt_number=attempt,
                            )
                    task_kwargs["memory_persist"] = persist_task_memory
                    task_ctx = task_kwargs.get("ctx")
                    if task_ctx is not None and hasattr(task_ctx, "with_extra"):
                        task_scope_context = dict(request.scope_context or {})
                        selected = task_scope_context.get("selected") or []
                        task_kwargs["ctx"] = task_ctx.with_extra(
                            runtime_root_run_id=str(plan_snapshot.get("root_run_id") or ""),
                            runtime_plan_id=str(plan_id),
                            runtime_task_id=str(task_id),
                            runtime_task_attempt_number=int(attempt),
                            project_context={"effective_scope_keys": [row.get("key") for row in selected],
                                             "effective_project_keys": [], "effective_team_keys": [],
                                             "scope_ceiling_keys": [row.get("key") for row in selected],
                                             "scope_context": task_scope_context},
                            effective_scope_context=task_scope_context,
                            memory_search_scope_keys=list(task_scope_context.get("keys") or []),
                            memory_execution_context=memory_execution_context(
                                task_scope_context.get("keys") or [], revision=int(task_scope_context.get("revision") or 0)),
                        )
                    execution = await self._execute_with_heartbeat(
                        plan_id=plan_id,
                        task_id=task_id,
                        attempt=attempt,
                        heartbeat_seconds=max(5.0, min(30.0, lease_seconds / 3)),
                        request=request,
                        lifecycle_agent_execution_id=execution_id,
                        runtime_log_parent={"entity_type": "step", "entity_id": current_step_id},
                        **task_kwargs,
                    )
                    if not isinstance(execution, TaskExecutionReceipt):
                        raise TypeError("executor must return TaskExecutionReceipt")
                    result = self.reducer.reduce(request=request, declaration=execution.declaration, verified=execution.verified)
                    await self.store.finish_attempt(
                        plan_id, task_id, expected_attempt_number=attempt,
                        execution=execution, result=result,
                    )
                    runtime_state = planner_kwargs.get("runtime_state")
                    if runtime_state is not None and hasattr(runtime_state, "add_task_result"):
                        runtime_state.add_task_result({
                            "plan_id": str(plan_id), "task_id": task_id,
                            "task_entity_id": task_entity_id, "intent": str(task_intent or "")[:600],
                            "executor": str(task_executor or ""), **result.model_dump(mode="json"),
                        })
                    if result.outcome.value == "completed":
                        yield OrchestratorEvent(type="task_attempt_succeeded", plan_id=str(plan_id), task_id=task_id, attempt=attempt, **trace_links)
                    yield OrchestratorEvent(
                        type={"completed": "task_completed", "needs_dependency": "task_needs_dependency", "unfulfillable": "task_unfulfillable"}[result.outcome.value],
                        plan_id=str(plan_id), task_id=task_id, attempt=attempt, outcome=result.outcome.value,
                        reason_code=result.reason_code, diagnostics=result.diagnostics,
                        output_states={key: {name: state[name] for name in ("status", "reason", "errors", "normalized_from") if name in state}
                                       for key, state in result.output_states.items()},
                        **trace_links,
                    )
                    yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.agent_end(
                        agent_execution_id=execution_id,
                        parent_entity_type="step",
                        parent_entity_id=current_step_id,
                        agent_slug=str(task_executor or "agent"),
                        # The agent did execute and returned a declaration.
                        # Business fulfillment belongs to task outcome, not
                        # the health of the agent process.
                        status="completed",
                        outcome=result.outcome.value,
                        result=result.model_dump(mode="json"),
                        plan_id=str(plan_id), iteration_id=iteration_id,
                        task_entity_id=task_entity_id, attempt_id=current_attempt_id,
                        step_id=current_step_id,
                        task_id=task_id,
                        attempt=attempt,
                    ))
                    yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.step_end(
                        step_id=current_step_id, iteration_id=iteration_id, status="completed",
                        outcome=result.outcome.value, summary=result.description,
                        plan_id=str(plan_id), task_id=task_id, task_entity_id=task_entity_id,
                        attempt=attempt, attempt_id=current_attempt_id, agent_execution_id=execution_id,
                    ))
                except asyncio.CancelledError:
                    failure = TaskAttemptFailure(
                        code="cancelled", message="Task execution cancelled", retryable=False,
                    )
                    try:
                        await self.store.finish_failure(
                            plan_id, task_id, failure, max_attempts=self.max_attempts,
                            expected_attempt_number=attempt,
                        )
                    except StaleTaskClaimError:
                        yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id),
                                                status="waiting_retry", reason="task_claim_superseded")
                        return
                    except Exception:
                        logger.exception(
                            "runtime_task_cancel_persist_failed plan_id=%s task_id=%s",
                            plan_id, task_id,
                        )
                    yield OrchestratorEvent(
                        type="task_attempt_failed", plan_id=str(plan_id), task_id=task_id,
                        attempt=attempt, error=failure.model_dump(mode="json"), **trace_links,
                    )
                    yield OrchestratorEvent(
                        type="task_failed", plan_id=str(plan_id), task_id=task_id,
                        attempt=attempt, status="cancelled", **trace_links,
                    )
                    yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.agent_end(
                        agent_execution_id=execution_id,
                        parent_entity_type="step", parent_entity_id=current_step_id,
                        agent_slug=str(task_executor or "agent"),
                        status="cancelled", outcome="cancelled",
                        plan_id=str(plan_id), iteration_id=iteration_id,
                        task_entity_id=task_entity_id, attempt_id=current_attempt_id,
                        step_id=current_step_id, task_id=task_id, attempt=attempt,
                    ))
                    yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.step_end(
                        step_id=current_step_id, iteration_id=iteration_id,
                        status="cancelled", outcome="cancelled", summary="Task execution cancelled",
                        plan_id=str(plan_id), task_id=task_id, task_entity_id=task_entity_id,
                        attempt=attempt, attempt_id=current_attempt_id, agent_execution_id=execution_id,
                    ))
                    raise
                except (TaskConfirmationRequired, InteractionRequired) as exc:
                    interaction = exc.interaction if isinstance(exc, InteractionRequired) else RuntimeInteraction.create(
                        InteractionQuestion(question=str(exc.payload.get("question") or exc.payload.get("summary") or "Подтвердите действие"), response_type="boolean"),
                        InteractionRequester(stage="agent", entity_id=execution_id, task_id=task_id, agent_slug=task_executor),
                        operation=exc.payload)
                    try:
                        interaction_event = await pause_user(interaction, task_id, attempt)
                    except StaleTaskClaimError:
                        yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id),
                                                status="waiting_retry", reason="task_claim_superseded")
                        return
                    yield OrchestratorEvent(type="task_paused", plan_id=str(plan_id), task_id=task_id, attempt=attempt, **trace_links)
                    yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.agent_end(
                        agent_execution_id=execution_id,
                        parent_entity_type="step",
                        parent_entity_id=current_step_id,
                        agent_slug=str(task_executor or "agent"),
                        status="paused",
                        outcome="confirmation_required",
                        plan_id=str(plan_id), iteration_id=iteration_id,
                        task_entity_id=task_entity_id, attempt_id=current_attempt_id,
                        step_id=current_step_id,
                        task_id=task_id,
                        attempt=attempt,
                    ))
                    yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.step_end(
                        step_id=current_step_id, iteration_id=iteration_id, status="paused",
                        outcome="confirmation_required", summary="Task requires confirmation",
                        plan_id=str(plan_id), task_id=task_id, task_entity_id=task_entity_id,
                        attempt=attempt, attempt_id=current_attempt_id, agent_execution_id=execution_id,
                    ))
                    yield interaction_event
                    yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="waiting_input")
                    return
                except TaskExecutionError as exc:
                    # A completed tool call may have changed an external
                    # system even if a later model/validation step failed.
                    # Until we can resume from a durable execution checkpoint,
                    # do not restart that task from its original prompt.
                    completed_task_calls = any(
                        entry.phase_id == task_id and entry.status == "succeeded"
                        for entry in getattr(getattr(planner_kwargs.get("runtime_state"), "tool_ledger", None), "entries", [])
                    )
                    retryable = bool(exc.retryable and not completed_task_calls)
                    runtime_state = planner_kwargs.get("runtime_state")
                    task_entries = [entry for entry in getattr(getattr(runtime_state, "tool_ledger", None), "entries", [])
                                    if entry.phase_id == task_id and entry.status == "succeeded"]
                    observed_partial = {
                        "receipts": [
                            {key: value for key, value in {
                                "success": True,
                                "operation": entry.operation,
                                "call_id": entry.call_id,
                                "result_id": entry.stored_result_id,
                                "result_observation": entry.result_observation,
                                "result_inline_complete": entry.result_inline_complete,
                                "result_source_complete": entry.result_source_complete,
                            }.items() if value is not None}
                            for entry in task_entries
                        ],
                        "sources": [source for entry in task_entries for source in entry.sources],
                        "artifacts": [],
                    }
                    if isinstance(exc.details, dict) and isinstance(exc.details.get("runtime_observed_partial"), dict):
                        observed_partial = exc.details["runtime_observed_partial"]
                    failure = TaskAttemptFailure(code=exc.code, message=str(exc), retryable=retryable,
                                                 details={**(exc.details or {}),
                                                          **({"runtime_observed_partial": observed_partial} if task_entries else {}),
                                                          **({"retry_suppressed": "task_has_completed_tool_calls"}
                                                             if completed_task_calls else {})})
                    retry_after_ms = exc.details.get("retry_after_ms") if isinstance(exc.details, dict) else None
                    retry_delay = max(0, int(retry_after_ms) / 1000) if isinstance(retry_after_ms, int) else self.retry_delay_seconds
                    try:
                        failed_task = await self.store.finish_failure(
                            plan_id, task_id, failure, max_attempts=self.max_attempts,
                            expected_attempt_number=attempt,
                            retry_at=datetime.now(timezone.utc) + timedelta(seconds=retry_delay),
                        )
                    except StaleTaskClaimError:
                        yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id),
                                                status="waiting_retry", reason="task_claim_superseded")
                        return
                    yield OrchestratorEvent(type="task_attempt_failed", plan_id=str(plan_id), task_id=task_id, attempt=(failed_task.attempts if hasattr(failed_task, "attempts") else failed_task.get("attempts")), error=failure.model_dump(mode="json"), **trace_links)
                    failed_status = failed_task.status if hasattr(failed_task, "status") else failed_task.get("status")
                    yield OrchestratorEvent(type=("task_retry_scheduled" if failed_status == "waiting_retry" else "task_failed"), plan_id=str(plan_id), task_id=task_id, attempt=attempt, **trace_links)
                    yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.agent_end(
                        agent_execution_id=execution_id,
                        parent_entity_type="step",
                        parent_entity_id=current_step_id,
                        agent_slug=str(task_executor or "agent"),
                        status="failed",
                        outcome="retry_scheduled" if failed_status == "waiting_retry" else "failed",
                        plan_id=str(plan_id), iteration_id=iteration_id,
                        task_entity_id=task_entity_id, attempt_id=current_attempt_id,
                        step_id=current_step_id,
                        task_id=task_id,
                        attempt=attempt,
                    ))
                    yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.step_end(
                        step_id=current_step_id, iteration_id=iteration_id, status=failed_status,
                        outcome="failed", summary="Task execution failed",
                        plan_id=str(plan_id), task_id=task_id, task_entity_id=task_entity_id,
                        attempt=attempt, attempt_id=current_attempt_id, agent_execution_id=execution_id,
                    ))
                except StaleTaskClaimError:
                    # Another worker reclaimed or completed this task. This
                    # execution no longer owns any lifecycle transition.
                    yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id),
                                            status="waiting_retry", reason="task_claim_superseded")
                    return
                except Exception as exc:
                    failure = TaskAttemptFailure(code=type(exc).__name__, message=str(exc) or "task execution failed", retryable=False)
                    try:
                        failed_task = await self.store.finish_failure(
                            plan_id, task_id, failure, max_attempts=self.max_attempts,
                            expected_attempt_number=attempt,
                        )
                    except StaleTaskClaimError:
                        yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id),
                                                status="waiting_retry", reason="task_claim_superseded")
                        return
                    yield OrchestratorEvent(type="task_attempt_failed", plan_id=str(plan_id), task_id=task_id, attempt=(failed_task.attempts if hasattr(failed_task, "attempts") else failed_task.get("attempts")), error=failure.model_dump(mode="json"), **trace_links)
                    yield OrchestratorEvent(type="task_failed", plan_id=str(plan_id), task_id=task_id, attempt=attempt, **trace_links)
                    yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.agent_end(
                        agent_execution_id=execution_id,
                        parent_entity_type="step",
                        parent_entity_id=current_step_id,
                        agent_slug=str(task_executor or "agent"),
                        status="failed",
                        outcome="failed",
                        plan_id=str(plan_id), iteration_id=iteration_id,
                        task_entity_id=task_entity_id, attempt_id=current_attempt_id,
                        step_id=current_step_id,
                        task_id=task_id,
                        attempt=attempt,
                    ))
                    yield OrchestratorEvent(type="_runtime_event", runtime_event=RuntimeEvent.step_end(
                        step_id=current_step_id, iteration_id=iteration_id, status="failed",
                        outcome="failed", summary="Task execution failed",
                        plan_id=str(plan_id), task_id=task_id, task_entity_id=task_entity_id,
                        attempt=attempt, attempt_id=current_attempt_id, agent_execution_id=execution_id,
                    ))
                continue
        await fail("scheduler_action_limit_exceeded", "iteration did not reach a terminal decision")
        yield OrchestratorEvent(type="plan_terminal", plan_id=str(plan_id), status="failed", error_code="scheduler_action_limit_exceeded")
