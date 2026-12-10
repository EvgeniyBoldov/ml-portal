"""
RuntimePipeline — thin coordinator with root TurnPreflight routing.

Responsibilities (and NOTHING else):
    1. Resolve tenant/user/chat ids from the incoming request.
    2. Load the platform snapshot (config + routable agents + policy).
    3. Run mechanical glossary/entity lookup and TurnPreflight.
    4. Route via optional registered memory tools to synthesis, clarification, or planning.
    5. Run the persisted graph only for an execution task.
    6. Hand off to `MemoryWriter.finalize` after an answer.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, AsyncGenerator, Awaitable, Callable, Dict, List, Optional
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.context import ToolContext
from app.agents.runtime_rbac_resolver import RuntimeRbacResolver
from app.core.http.clients import LLMClientProtocol
from app.core.logging import get_logger
from app.runtime.assembler import PipelineAssembler
from app.runtime.budgets import BudgetExceededError, BudgetRegistry, BudgetResolver
from app.runtime.contracts import ExecutionMode, PipelineRequest, PipelineStopReason
from app.runtime.context_snapshot import compact_snapshot, prompt_snapshot, serialize_limits
from app.runtime.entity_ids import (
    interaction_id as _interaction_id,
    memory_component_entity_id as _memory_component_entity_id,
    memory_orchestrator_id as _memory_orchestrator_id,
    planner_orchestrator_id,
    root_route_policy_id as _root_route_policy_id,
    turn_preflight_orchestrator_id as _turn_preflight_orchestrator_id,
)
from app.runtime.events import OrchestrationPhase, RuntimeEvent, RuntimeEventType
from app.runtime.memory.fact_extractor import AgentResultSnippet
from app.runtime.memory.transport import TurnMemory
from app.runtime.operation_errors import RuntimeErrorCode
from app.runtime.platform_config import PlatformConfigLoader
from app.runtime.stages.graph_planning_stage import GraphPlanningOutcomeKind
from app.runtime.turn_state import RuntimeTurnState
from app.core.prometheus_metrics import memory_writer_finalize_failures_total
from app.models.system_llm_role import SystemLLMRoleType
from app.runtime.memory.recall import MemoryRecallContext
from app.runtime.memory.mechanical_lookup import MechanicalLookupService
from app.runtime.memory.project_context import ProjectContextResolver
from app.runtime.memory.effective_scope import EffectiveScopeContext, ScopeIdentity, merge_selection
from app.services.memory_scope_catalog import resolve_memory_scopes
from app.runtime.memory.execution_context import memory_execution_context
from app.runtime.turn_preflight import TaskBrief, TurnPreflight, TurnPreflightDecision
from app.runtime.direct_grounding import validate_direct_grounding
from app.runtime.root_route_policy import RootRoutePolicy, RootRouteRecommendation
from app.runtime.phase_limits import stream_synthesis_with_deadline
from app.runtime.interaction import InteractionQuestion, InteractionRequester, RuntimeInteraction, interaction_from_context, require_interaction_allowed
from app.services.agent_service import AgentService
from app.services.permission_service import PermissionService
from app.services.system_llm_role_service import SystemLLMRoleService
from app.services.runtime_event_logger import (
    RuntimeEventJournalFactory,
    RuntimeEventLogger,
    RuntimeLogContext,
    RuntimeLoggingLevel,
)
from app.runtime.context_outcome import RuntimeOutcomeProjector

# Memory writeback runs via Celery (single canonical execution mode).
RUNTIME_MEMORY_INLINE = False
logger = get_logger(__name__)


def _policy_disposition(
    recommendation: RootRouteRecommendation | None,
    effective_route: str,
) -> str:
    if recommendation is None or recommendation.status != "matched" or not recommendation.route_hint:
        return "not_applicable"
    if effective_route == recommendation.route_hint:
        return "accepted"
    if effective_route == "tool_call":
        return "modified"
    return "rejected"


def _policy_route_reason_code(
    recommendation: RootRouteRecommendation | None,
    effective_route: str,
) -> str:
    if recommendation is None:
        return "no_policy_recommendation"
    if recommendation.status == "unmatched":
        return "policy_unmatched"
    if effective_route == recommendation.route_hint:
        return "policy_recommendation_accepted"
    if effective_route == "tool_call":
        return "policy_recommendation_modified_by_context"
    return "policy_recommendation_rejected_by_context"


def _sources_from_selected_evidence(run_context: dict[str, Any]) -> list[dict[str, Any]]:
    """Project citations only from evidence explicitly selected for synthesis."""
    evidence = run_context.get("evidence") if isinstance(run_context, dict) else []
    sources: dict[str, dict[str, Any]] = {}

    def add(item: Any) -> None:
        if not isinstance(item, dict):
            return
        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        source_id = str(item.get("source_id") or item.get("document_id") or
                        item.get("id") or metadata.get("source_id") or
                        item.get("artifact_id") or item.get("url") or "").strip()
        refs = item.get("source_references") or item.get("sources") or []
        if source_id:
            sources.setdefault(source_id, {
                "source_id": source_id,
                **({"source_name": item.get("title") or item.get("name") or metadata.get("document_title")}
                   if item.get("title") or item.get("name") or metadata.get("document_title") else {}),
                **({"url": item["url"]} if item.get("url") else {}),
                **({"excerpt": str(item["text"])[:500]} if item.get("text") else {}),
                **{key: item[key] for key in (
                    "kind", "source_type", "document_id", "artifact_id", "artifact",
                    "chunk_id", "page", "score", "representation_id", "start", "end",
                ) if item.get(key) is not None},
            })
        if isinstance(refs, list):
            for ref in refs:
                add(ref)

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            if isinstance(value.get("data"), (dict, list)):
                walk(value["data"])
            for key in ("hits", "items", "sources"):
                rows = value.get(key)
                if isinstance(rows, list):
                    for row in rows:
                        add(row)
            groups = value.get("groups")
            if isinstance(groups, list):
                for group in groups:
                    walk(group)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(evidence or [])
    return list(sources.values())


async def _run_preflight_phase(
    wall_time_ms: int | None,
    operation: Callable[[], Awaitable[Any]],
) -> Any:
    timeout_s = wall_time_ms / 1000 if wall_time_ms else None
    async with asyncio.timeout(timeout_s):
        return await operation()


async def _base_scope_context(session, *, chat_context: dict[str, Any], user_id: UUID, tenant_id: UUID) -> EffectiveScopeContext:
    from app.services.memory_scope_preferences_service import MemoryScopePreferencesService
    return await MemoryScopePreferencesService(session).resolve_context(
        user_id=user_id, tenant_id=tenant_id, chat_context=chat_context,
    )


async def _turn_scope_context(session, parent: EffectiveScopeContext, decision: TurnPreflightDecision,
                              lookup: dict[str, Any]) -> EffectiveScopeContext:
    selection = decision.scope_selection
    resolve_keys = list(dict.fromkeys([*selection.keys, *selection.mentioned_keys]))
    rows = await resolve_memory_scopes(session, resolve_keys) if resolve_keys else []
    previous = {item.key: item for item in parent.selected}
    identities = {row.key: ScopeIdentity(id=str(row.id), key=row.key, type="scope",
                 name=row.name, source="turn",
                 matched_forms=next((item.get("matched_forms", []) for item in lookup.get("scope_candidates", [])
                                     if item.get("key") == row.key), [])[:12],
                 rationale=selection.rationale)
                 for row in rows}
    merged = merge_selection(parent, selection, {**previous, **identities}, source="turn")
    ambiguities = list(parent.ambiguities)
    for ambiguity in lookup.get("scope_ambiguities", []):
        if ambiguity not in ambiguities:
            ambiguities.append(ambiguity)
    return merged.model_copy(update={"ceiling_keys": merged.keys, "ambiguities": ambiguities[:20]})


def _project_context_payload(context: EffectiveScopeContext, base: dict[str, Any]) -> dict[str, Any]:
    origins = {item.key: item.source for item in context.selected}
    selected_turn = [item for item in context.selected if item.source == "turn"]
    scope_source = "turn" if any(item.source == "turn" for item in context.selected) else \
                   "chat_context" if any(item.source == "chat_focus" for item in context.selected) else \
                   "user_default" if any(item.source in {"user_default", "user_project_default"} for item in context.selected) else \
                   "tenant_default" if context.selected else "none"
    return {**base, "execution_context": memory_execution_context(context.keys, revision=context.revision),
            "effective_scope_keys": context.keys,
            "effective_team_keys": [],
            "effective_project_keys": [], "explicit_project_keys": [],
            "explicit_scope_keys": [item.key for item in selected_turn],
            "scope_origins": origins, "scope_revision": context.revision,
            "scope_context": context.model_payload(), "scope_ceiling_keys": context.ceiling_keys,
            "mentioned_scope_keys": [item.key for item in context.mentioned],
            "scope_selection_explicit": context.mode == "replace" or any(item.source == "turn" for item in context.selected),
            "suppress_scope_default": context.explicit_clear,
            "suppress_team_default": False, "suppress_project_default": False,
            "source": "explicit" if scope_source == "turn" else scope_source,
            "scope_source": scope_source}


def _recent_dialogue(messages: list[dict[str, Any]], *, limit: int = 8, max_chars: int = 1_200) -> list[dict[str, Any]]:
    """Bound transcript projection for the routing role, never a raw journal."""
    result: list[dict[str, Any]] = []
    for message in messages[-limit:]:
        if not isinstance(message, dict) or message.get("role") not in {"user", "assistant"}:
            continue
        content = str(message.get("content") or "").strip()
        if content:
            result.append({**{key: message[key] for key in ("message_id", "created_at", "source_run_id", "status") if message.get(key)},
                           "role": str(message["role"]), "content": content[:max_chars],
                           "truncated": bool(message.get("truncated")) or len(content) > max_chars})
    return result


def _sandbox_branch_id(overrides: dict[str, Any] | None) -> str | None:
    value = (overrides or {}).get("sandbox_branch_id")
    return str(value) if value else None


def _extract_resume_checkpoint(request: PipelineRequest) -> Optional[Dict[str, Any]]:
    continuation_meta = request.continuation_meta if isinstance(request.continuation_meta, dict) else {}
    checkpoint = continuation_meta.get("resume_checkpoint")
    return checkpoint if isinstance(checkpoint, dict) else None


def _extract_effective_goal(request: PipelineRequest, checkpoint: Optional[Dict[str, Any]]) -> str:
    if isinstance(checkpoint, dict):
        for key in ("original_goal", "original_user_request"):
            value = str(checkpoint.get(key) or "").strip()
            if value:
                return value

        source_snapshot = checkpoint.get("source_context_snapshot")
        if isinstance(source_snapshot, dict):
            source_inputs = source_snapshot.get("inputs")
            if isinstance(source_inputs, dict):
                for key in ("goal", "user_request"):
                    value = str(source_inputs.get(key) or "").strip()
                    if value:
                        return value

    return str(request.request_text or "").strip()


def _build_continuation_state(
    request: PipelineRequest,
    checkpoint: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    if not isinstance(checkpoint, dict):
        return {}

    paused_action = checkpoint.get("paused_action") if isinstance(checkpoint.get("paused_action"), dict) else {}
    paused_context = checkpoint.get("paused_context") if isinstance(checkpoint.get("paused_context"), dict) else {}
    resumed_from_run_id = ""
    continuation_meta = request.continuation_meta if isinstance(request.continuation_meta, dict) else {}
    if continuation_meta.get("resumed_from_run_id"):
        resumed_from_run_id = str(continuation_meta.get("resumed_from_run_id"))
    elif checkpoint.get("source_run_id"):
        resumed_from_run_id = str(checkpoint.get("source_run_id"))

    original_goal = _extract_effective_goal(request, checkpoint)
    structured: Dict[str, Any] = {
        "mode": "resume",
        "resume_action": str(checkpoint.get("resume_action") or "").strip(),
        "resumed_from_run_id": resumed_from_run_id,
        "original_goal": original_goal,
        "paused_action": paused_action,
        "paused_context": paused_context,
        "user_response": str(checkpoint.get("user_input") or request.request_text or "").strip(),
    }
    if "interaction_response" in checkpoint:
        structured["interaction_response"] = checkpoint["interaction_response"]
    if structured["resume_action"] == "timer_elapsed":
        for key in ("pause_id", "planned_wake_at", "actual_wake_at", "segment_started_at"):
            if checkpoint.get(key) is not None:
                structured[key] = checkpoint[key]
    history = [dict(item) for item in paused_context.get("clarification_history", []) if isinstance(item, dict)]
    interaction = interaction_from_context(paused_context)
    if interaction is not None and "interaction_response" in checkpoint:
        history.append({"question": interaction.question, "answer": checkpoint["interaction_response"]})
    elif structured["resume_action"] == "input":
        question = str(paused_context.get("question") or paused_action.get("question") or "").strip()
        if question and structured["user_response"]:
            history.append({"question": question, "answer": structured["user_response"]})
    if history:
        structured["clarification_history"] = history
    source_snapshot = checkpoint.get("source_context_snapshot")
    if isinstance(source_snapshot, dict) and source_snapshot:
        structured["source_context_snapshot"] = source_snapshot
    return {key: value for key, value in structured.items() if value not in ("", None, [], {})}


def _extract_effective_user_query(request: PipelineRequest, checkpoint: Optional[Dict[str, Any]]) -> str:
    if isinstance(checkpoint, dict):
        user_input = str(checkpoint.get("user_input") or "").strip()
        if user_input:
            return user_input
        resume_action = str(checkpoint.get("resume_action") or "").strip().lower()
        if resume_action == "confirm":
            return "[confirmation]"
        if resume_action == "cancel":
            return "[cancel]"
    return str(request.request_text or "").strip()


def _extract_execution_mode(request: PipelineRequest, checkpoint: Optional[Dict[str, Any]]) -> ExecutionMode:
    if isinstance(getattr(request, "execution_mode", None), ExecutionMode):
        return request.execution_mode
    requested = str(getattr(request, "execution_mode", "") or "").strip().lower()
    if requested == ExecutionMode.THINKING.value:
        return ExecutionMode.THINKING
    if requested == ExecutionMode.NORMAL.value:
        return ExecutionMode.NORMAL

    if isinstance(checkpoint, dict):
        source_snapshot = checkpoint.get("source_context_snapshot")
        if isinstance(source_snapshot, dict):
            meta = source_snapshot.get("meta")
            if isinstance(meta, dict):
                value = str(meta.get("execution_mode") or "").strip().lower()
                if value == ExecutionMode.THINKING.value:
                    return ExecutionMode.THINKING
        value = str(checkpoint.get("execution_mode") or "").strip().lower()
        if value == ExecutionMode.THINKING.value:
            return ExecutionMode.THINKING
    return ExecutionMode.NORMAL


def _build_question_answer_event(
    *,
    run_id: str,
    orchestrator_id: str,
    checkpoint: Optional[Dict[str, Any]],
) -> Optional[RuntimeEvent]:
    if not isinstance(checkpoint, dict):
        return None

    resume_action = str(checkpoint.get("resume_action") or "").strip().lower()
    if resume_action not in {"input", "confirm"}:
        return None

    paused_action = checkpoint.get("paused_action") if isinstance(checkpoint.get("paused_action"), dict) else {}
    paused_context = checkpoint.get("paused_context") if isinstance(checkpoint.get("paused_context"), dict) else {}

    question = str(
        paused_context.get("question")
        or paused_action.get("question")
        or paused_context.get("message")
        or paused_action.get("message")
        or ""
    ).strip()
    user_answer = str(checkpoint.get("user_input") or "").strip()
    if resume_action == "confirm" and not user_answer:
        user_answer = "Подтверждено"

    question_kind = "confirm" if resume_action == "confirm" else "clarify"
    source_run_id = str(checkpoint.get("source_run_id") or "").strip() or None

    return RuntimeEvent.question_answer(
        interaction_id=_interaction_id(str(run_id)),
        parent_entity_id=orchestrator_id,
        resume_action=resume_action,
        question=question or None,
        user_answer=user_answer or None,
        source_run_id=source_run_id,
        question_kind=question_kind,
    )


class RuntimePipeline:
    """Coordinator. Stateless between turns; all turn state lives in
    per-turn state objects built by the assembler."""

    def __init__(
        self,
        *,
        session: AsyncSession,
        llm_client: LLMClientProtocol,
    ) -> None:
        self._session = session
        self._llm_client = llm_client
        self._assembler = PipelineAssembler(
            session=session, llm_client=llm_client,
        )
        self._chat_tail_tasks: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------------ #
    # Public entrypoint                                                  #
    # ------------------------------------------------------------------ #

    async def execute(
        self,
        request: PipelineRequest,
        ctx: ToolContext,
    ) -> AsyncGenerator[RuntimeEvent, None]:
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        checkpoint = _extract_resume_checkpoint(request)
        continuation = _build_continuation_state(request, checkpoint)
        resumed_from_run_id = continuation.get("resumed_from_run_id") if isinstance(continuation, dict) else None
        sandbox_run_id = (request.sandbox_overrides or {}).get("sandbox_run_id")
        candidate_run_id = request.runtime_run_id or sandbox_run_id or resumed_from_run_id
        try:
            run_id = UUID(str(candidate_run_id)) if candidate_run_id else uuid4()
        except (TypeError, ValueError):
            run_id = uuid4()
        run_id_str = str(run_id)
        sandbox_run = bool(sandbox_run_id)
        emitter = RuntimeEventJournalFactory.create(
            context=RuntimeLogContext(
                run_id=run_id,
                level=RuntimeLoggingLevel.FULL,
                origin="sandbox" if sandbox_run else "chat",
                tenant_id=UUID(request.tenant_id), user_id=UUID(request.user_id),
                chat_id=UUID(request.chat_id) if request.chat_id else None,
                entity_type="run", entity_id=run_id_str,
                stream_logs=sandbox_run, stream_progress=True,
            ),
            session_factory=ctx.get_runtime_deps().session_factory,
        )
        ctx.extra["runtime_root_run_id"] = run_id_str
        ctx.extra["runtime_event_logger"] = emitter
        ctx.extra["runtime_root_event_logger"] = emitter
        ctx.extra["runtime_logging_level"] = RuntimeLoggingLevel.FULL.value
        ctx.extra["runtime_preparation_started_at"] = started_at
        a2a_meta = request.continuation_meta.get("a2a") if isinstance(request.continuation_meta, dict) else None
        launch_fields: dict[str, Any] = {}
        if isinstance(a2a_meta, dict):
            launch_fields["launch_source"] = "a2a"
            for field, source in (("a2a_task_id", "task_id"), ("a2a_conversation_id", "conversation_id")):
                value = a2a_meta.get(source)
                if isinstance(value, str) and value:
                    launch_fields[field] = value[:255]
            # The planning stage forwards this identity to agent_start events.
            ctx.extra["a2a_launch"] = launch_fields
            if confirmed_task := request.continuation_meta.get("a2a_confirmation_task_id"):
                ctx.extra["a2a_confirmation_task_id"] = confirmed_task
        run_terminal = False

        async def finish_run(status: str, *, error_stage: str | None = None) -> None:
            nonlocal run_terminal
            if run_terminal:
                return
            await emitter.close_open_lifecycles(status=status, phase=OrchestrationPhase.PIPELINE)
            if error_stage:
                await emitter.emit(RuntimeEvent.error(
                    "Runtime execution failed",
                    error_code="runtime_execution_failed",
                    stage=error_stage,
                    source="runtime",
                    parent_entity_type="run", parent_entity_id=run_id_str,
                ), phase=OrchestrationPhase.PIPELINE)
            await emitter.emit(
                RuntimeEvent.run_end(run_id=run_id_str, status=status),
                phase=OrchestrationPhase.PIPELINE,
            )
            run_terminal = True

        yield await emitter.emit(RuntimeEvent.run_start(
            run_id=run_id_str,
            context_snapshot=compact_snapshot(
                inputs={"user_request": request.request_text},
                meta={"preparation_status": "started"},
            ),
            **launch_fields,
        ), phase=OrchestrationPhase.PIPELINE)
        if continuation.get("resume_action") == "timer_elapsed":
            yield await emitter.emit(RuntimeEvent.status(
                "timer_resumed", pause_id=continuation.get("pause_id"),
                actual_wake_at=continuation.get("actual_wake_at"),
                segment_started_at=continuation.get("segment_started_at"),
            ), phase=OrchestrationPhase.PIPELINE)
        yield await emitter.emit(RuntimeEvent.status(
            "request_preparation_started",
            parent_entity_type="run", parent_entity_id=run_id_str,
        ), phase=OrchestrationPhase.PIPELINE)
        budget_usage = checkpoint.get("budget_usage") if isinstance(checkpoint, dict) else {}
        prior_active_wall_ms = int((budget_usage or {}).get("active_wall_time_ms") or 0) if isinstance(budget_usage, dict) else 0
        try:
            self._apply_sandbox_overrides(request, ctx)
            platform = await PlatformConfigLoader(self._session).load()
            run_limits = await BudgetResolver(self._session).resolve_run(
                platform.config, request.sandbox_overrides,
            )
        except asyncio.CancelledError:
            terminal_task = asyncio.create_task(finish_run("cancelled"))
            await asyncio.shield(terminal_task)
            raise
        except Exception:
            await finish_run("failed", error_stage="runtime_limits")
            raise
        remaining_wall_ms = max(0, run_limits.wall_time_ms - prior_active_wall_ms) if run_limits.wall_time_ms else None
        deadline = started_at + remaining_wall_ms / 1000 if remaining_wall_ms is not None else None
        if deadline is not None:
            ctx.extra["runtime_deadline_monotonic"] = deadline
        stream = self._execute_stream(request, ctx).__aiter__()
        try:
            while True:
                try:
                    if deadline is None:
                        event = await anext(stream)
                    else:
                        remaining = deadline - loop.time()
                        if remaining <= 0:
                            raise TimeoutError("runtime run wall-time limit exceeded")
                        async with asyncio.timeout(remaining):
                            event = await anext(stream)
                except StopAsyncIteration:
                    break
                except TimeoutError as exc:
                    yield await emitter.emit(RuntimeEvent.error(
                        "Runtime wall-time budget exceeded", recoverable=False,
                        error_code=RuntimeErrorCode.AGENT_WALL_TIME_EXCEEDED,
                        retryable=False, user_message="The request exceeded its execution time limit.",
                        operator_message=str(exc) or "runtime run wall-time limit exceeded", source="runtime",
                        parent_entity_type="run", parent_entity_id=run_id_str,
                    ), phase=OrchestrationPhase.PIPELINE)
                    await finish_run("failed")
                    yield RuntimeEvent.stop(PipelineStopReason.BUDGET_EXCEEDED.value, run_id=run_id_str)
                    break
                if event.type == RuntimeEventType.RUN_END:
                    run_terminal = True
                if event.type == RuntimeEventType.STOP and isinstance(event.data.get("context"), dict):
                    registry = ctx.extra.get("runtime_budget_registry")
                    event.data["context"]["runtime_budget_usage"] = {
                        "entities": registry.export_usage() if registry is not None else {},
                        "active_wall_time_ms": prior_active_wall_ms + int((loop.time() - started_at) * 1000),
                    }
                yield event
        except asyncio.CancelledError:
            terminal_task = asyncio.create_task(finish_run("cancelled"))
            await asyncio.shield(terminal_task)
            raise
        except Exception:
            await finish_run(
                "failed",
                error_stage="runtime_execution" if ctx.extra.get("runtime_preparation_complete") else "runtime_preparation",
            )
            raise
        finally:
            if not run_terminal and not ctx.extra.get("runtime_terminal_delegated"):
                await finish_run("failed", error_stage="missing_run_terminal")
            await stream.aclose()
            executor = self._assembler.__dict__.get("agent_executor")
            close = getattr(executor, "aclose", None)
            if close is not None:
                await close()

    async def _execute_stream(
        self,
        request: PipelineRequest,
        ctx: ToolContext,
    ) -> AsyncGenerator[RuntimeEvent, None]:
        if request.confirmation_tokens:
            ctx.extra["confirmation_tokens"] = list(request.confirmation_tokens)
        chat_id: Optional[UUID] = UUID(request.chat_id) if request.chat_id else None
        user_id = UUID(request.user_id)
        tenant_id = UUID(request.tenant_id)

        resume_checkpoint = _extract_resume_checkpoint(request)
        continuation_state = _build_continuation_state(request, resume_checkpoint)
        if request.continuation_meta.get("durable_runtime") is True:
            continuation_state["durable_runtime"] = True
            if request.continuation_meta.get("durable_timezone"):
                continuation_state["durable_timezone"] = request.continuation_meta["durable_timezone"]
        run_id_str = str(ctx.extra["runtime_root_run_id"])
        run_id = UUID(run_id_str)
        sandbox_run = bool((request.sandbox_overrides or {}).get("sandbox_run_id"))
        root_logger = ctx.extra["runtime_root_event_logger"]
        emitter = root_logger
        preparation_started_at = ctx.extra["runtime_preparation_started_at"]

        platform = await PlatformConfigLoader(self._session).load()
        ctx.extra.setdefault("interaction_policy", dict(platform.config.get("interaction_policy") or {}))
        effective_goal = _extract_effective_goal(request, resume_checkpoint)
        effective_user_query = _extract_effective_user_query(request, resume_checkpoint)
        execution_mode = _extract_execution_mode(request, resume_checkpoint)

        # --- RBAC resolve FIRST (before memory build) -----------------
        # If agent_slug is denied by RBAC, we treat it as None (fallback to default)
        explicit_slug = request.agent_slug
        available_agents, planner_rbac_audit = await self._resolve_available_agents_for_planner(
            platform=platform,
            explicit_slug=explicit_slug,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        # Sanitize against planner-visible slugs, not raw dict rows.
        available_agent_slugs = {
            str(item.get("slug") or "").strip()
            for item in available_agents
            if str(item.get("slug") or "").strip()
        }
        effective_agent_slug = explicit_slug if explicit_slug in available_agent_slugs else None

        # --- Facts: read before root routing --------------------------
        # Confirmed user/tenant facts are small, explicit operational context
        # (such as a user's default Jira project).  They must be visible to
        # preflight and planner; document/project memory remains search-only.
        turn_mem = await self._assembler.memory_builder.build(
            goal=effective_goal,
            chat_id=chat_id,
            user_id=user_id,
            tenant_id=tenant_id,
            messages=list(request.messages or []),
            agent_slug=effective_agent_slug,  # RBAC-sanitized
            attachments=list(request.attachments or []),
            platform_config=platform.config,
            sandbox_overrides=request.sandbox_overrides,
            load_durable_memory=True,
        )
        # Runtime facts are contextual rather than durable: they are fresh on
        # every turn and therefore must never enter MemoryWriter. Keep the
        # ISO date and its timezone explicit so relative dates are not
        # silently interpreted in an arbitrary server locale.
        turn_mem.planner_memory_context = [
            *turn_mem.planner_memory_context,
            {
                "scope": "runtime",
                "kind": "fact",
                "subject": "current_date",
                "value": datetime.now(timezone.utc).date().isoformat(),
                "timezone": "UTC",
                "confidence": 1.0,
            },
        ]
        branch_id = _sandbox_branch_id(request.sandbox_overrides)
        chat_context = (
            request.chat_context_snapshot.model_dump(mode="json")
            if request.chat_context_snapshot is not None
            else {"chat_id": chat_id, "sandbox_branch_id": branch_id, "revision": 0}
        )
        from app.runtime.datastore_context import load_prior_result_inventory
        prior_result_inventory = await load_prior_result_inventory(
            session=self._session, chat_snapshot=chat_context, chat_id=str(chat_id),
            owner_id=str(user_id), branch_id=branch_id, tenant_id=tenant_id, user_id=user_id,
        )
        # TurnPreflight receives authorized metadata so it can route a followup
        # that refers to prior datasets; payloads remain absent and import is
        # still an explicit planner/task choice.
        chat_context["prior_result_inventory"] = prior_result_inventory
        base_scope_context = await _base_scope_context(
            self._session, chat_context=chat_context,
            user_id=user_id, tenant_id=tenant_id,
        )
        project_context = await ProjectContextResolver(self._session).resolve(
            request_text=effective_user_query,
            facts=[],  # Explicit profile preferences are the sole source of defaults.
            chat_project_keys=[],
        )
        turn_mem.project_context = {
            **_project_context_payload(base_scope_context, project_context.as_dict()),
            "explicit_scope_keys": [],
        }
        # The typed context is visible to planner/task construction and is
        # also the authoritative default for agent memory.search calls.
        ctx.extra["memory_search_scope_keys"] = turn_mem.project_context["scope_context"]["keys"]
        ctx.extra["project_context"] = turn_mem.project_context
        ctx.extra["memory_execution_context"] = turn_mem.project_context["execution_context"]

        yield await emitter.emit(RuntimeEvent.status(
            "request_preparation_completed",
            duration_ms=int((asyncio.get_running_loop().time() - preparation_started_at) * 1000),
            available_agent_count=len(available_agents),
            user_memory_entries=len(turn_mem.durable_snapshot.user_facts),
            tenant_memory_entries=len(turn_mem.durable_snapshot.tenant_facts),
            project_scope_count=len(turn_mem.project_context["scope_context"]["keys"]),
            parent_entity_type="run", parent_entity_id=run_id_str,
        ), phase=OrchestrationPhase.PIPELINE)
        ctx.extra["runtime_preparation_complete"] = True

        # Initialize RuntimeTurnState as the single source of truth
        # For resume, use the original run_id; otherwise generate new
        # Persist the canonical root flow for ordinary chat as well as Sandbox.
        # Chat progress remains a separate, safe projection; only the admin
        # runtime trace reader exposes the redacted diagnostic journal.
        run_logging_level = RuntimeLoggingLevel.FULL.value

        runtime_state = RuntimeTurnState.from_seed(
            run_id=run_id,
            chat_id=chat_id,
            user_id=user_id,
            tenant_id=tenant_id,
            goal=effective_goal,
            current_user_query=effective_user_query,
            memory_bundle=turn_mem.memory_bundle,
            attachment_contexts=list(request.attachments or []),
            continuation=continuation_state,
        )
        runtime_state.register_descendant_logging_level(RuntimeLoggingLevel.FULL.value)
        from app.runtime.run_context import RunContext
        from app.services.runtime_run_context_service import RuntimeRunContextService
        saved_context = None
        if continuation_state and request.chat_id:
            saved_context = await RuntimeRunContextService(self._session).load(
                run_id=str(run_id), chat_id=request.chat_id, owner_id=request.user_id, branch_id=branch_id, tenant_id=request.tenant_id)
        runtime_state.run_context = saved_context or RunContext(
            original_request=request.request_text, goal=effective_goal,
            artifact_descriptions={item["artifact_id"]: item.get("description", "")
                for item in chat_context.get("artifacts", []) if item.get("artifact_id")},
            chat_snapshot=chat_context, recent_dialogue=_recent_dialogue(list(request.messages or [])))
        runtime_state.run_context.prior_result_inventory = prior_result_inventory
        ctx.extra["runtime_turn_state"] = runtime_state
        ctx.extra["runtime_branch_id"] = branch_id
        runtime_state.execution_mode = execution_mode
        orchestrator_id = planner_orchestrator_id(run_id_str)
        ctx.extra["runtime_logging_level"] = run_logging_level
        yield await emitter.emit(
            RuntimeEvent.status(
                "memory_snapshot_loaded",
                user_entries=len(turn_mem.durable_snapshot.user_facts),
                tenant_entries=len(turn_mem.durable_snapshot.tenant_facts),
                planner_entries=len(turn_mem.planner_memory_context),
                parent_entity_type="run",
                parent_entity_id=run_id_str,
            ),
            phase=OrchestrationPhase.PIPELINE,
        )

        budget_resolver = BudgetResolver(self._session)
        run_limits_v2 = await budget_resolver.resolve_run(platform.config, request.sandbox_overrides)
        preflight_limits = await budget_resolver.resolve_orchestrator("turn_preflight", request.sandbox_overrides)
        budget_registry = BudgetRegistry(run_limits=run_limits_v2)
        saved_budget_usage = resume_checkpoint.get("budget_usage") if isinstance(resume_checkpoint, dict) else None
        if isinstance(saved_budget_usage, dict):
            budget_registry.restore_usage(saved_budget_usage.get("entities"))
        ctx.extra["runtime_budget_registry"] = budget_registry
        budget_registry.register(
            entity_type="run", entity_id=run_id_str, parent_entity_id=None,
            limits=run_limits_v2.as_entity_limits(),
        )
        budget_registry.register(
            entity_type="orchestrator", entity_id=_turn_preflight_orchestrator_id(run_id_str),
            parent_entity_id=run_id_str, role="turn_preflight", limits=preflight_limits,
        )

        run_context_snapshot = compact_snapshot(
            inputs={
                "user_request": request.request_text,
                "goal": effective_goal,
                "current_user_query": effective_user_query,
            },
            limits=serialize_limits(run_limits_v2.as_entity_limits()),
            meta={
                "agent_slug": effective_agent_slug or explicit_slug,
                "model": request.model,
                "execution_mode": execution_mode.value,
                "continuation": continuation_state or None,
            },
        )
        yield await emitter.emit(RuntimeEvent.status(
            "run_context_snapshot",
            context_snapshot=run_context_snapshot,
            parent_entity_type="run", parent_entity_id=run_id_str,
        ), phase=OrchestrationPhase.PIPELINE)
        answered_interaction = interaction_from_context(continuation_state.get("paused_context"))
        if answered_interaction is not None and "interaction_response" in continuation_state:
            requester = answered_interaction.requester
            yield await emitter.emit(RuntimeEvent(RuntimeEventType.QUESTION_ANSWER, {
                "entity_type": "interaction", "entity_id": answered_interaction.id,
                "parent_entity_type": "agent_execution" if requester.stage == "agent" else ("planner_iteration" if requester.stage == "planner" else "orchestrator"),
                "parent_entity_id": requester.entity_id,
                "requester": requester.model_dump(mode="json"), "question": answered_interaction.question,
                "response": continuation_state["interaction_response"],
                "user_answer": str(continuation_state["interaction_response"]), "resume_action": "answer",
            }), phase=OrchestrationPhase.PIPELINE)
        # Root routing intentionally happens before any planner-only memory
        # preparation.  Mechanical lookup contains ids/aliases only.
        preflight_id = _turn_preflight_orchestrator_id(run_id_str)
        resuming_interaction = interaction_from_context(continuation_state.get("paused_context"))
        # Old signed confirmation checkpoints also belong to a saved task.
        resume_graph = (resuming_interaction is not None and resuming_interaction.requester.stage in {"planner", "agent"}) or (
            resuming_interaction is None and continuation_state.get("resume_action") == "confirm") or (
            continuation_state.get("durable_runtime") is True
            and continuation_state.get("resume_action") in {"timer_elapsed", "segment_recovered"})
        root_route_recommendation = None
        delegated = getattr(ctx.extra.get("durable_segment"), "delegated", False) is True
        preflight_started = False
        recent_dialogue = _recent_dialogue(list(request.messages or []))
        if not resume_graph:
            # Keep the same bounded, provenance-bearing dialogue for the root
            # policy signal and TurnPreflight. TurnPreflight owns the task brief.
            selected_messages = set(runtime_state.run_context.task_brief.get("message_refs") or [])
            recent_ids = {item.get("message_id") for item in recent_dialogue}
            runtime_state.run_context.recent_dialogue = [
                *[item for item in runtime_state.run_context.recent_dialogue
                  if item.get("message_id") in selected_messages and item.get("message_id") not in recent_ids],
                *recent_dialogue,
            ]
        if not resume_graph and not delegated and not explicit_slug:
            policy_id = _root_route_policy_id(run_id_str)
            root_route_recommendation = RootRoutePolicy.evaluate(
                effective_user_query,
                available_agents,
                recommendation_id=policy_id,
                effective_goal=effective_goal,
                recent_dialogue=recent_dialogue,
                continuation=continuation_state,
            )
            yield await emitter.emit(RuntimeEvent.route_policy_start(
                policy_id=policy_id,
                run_id=run_id_str,
                recommendation_id=policy_id,
                current_user_query=effective_user_query,
                effective_goal=effective_goal,
                dialogue_message_count=len(recent_dialogue),
                dialogue_truncated=any(bool(item.get("truncated")) for item in recent_dialogue),
            ), phase=OrchestrationPhase.PIPELINE)
            yield await emitter.emit(RuntimeEvent.route_policy_decision(
                policy_id=policy_id,
                run_id=run_id_str,
                **root_route_recommendation.model_dump(mode="json"),
            ), phase=OrchestrationPhase.PIPELINE)
            yield await emitter.emit(RuntimeEvent.route_policy_end(
                policy_id=policy_id, run_id=run_id_str,
            ), phase=OrchestrationPhase.PIPELINE)
        if resume_graph:
            lookup = {}
            decision = TurnPreflightDecision(route="planner", task_brief=TaskBrief.model_validate(runtime_state.run_context.task_brief)
                if runtime_state.run_context.task_brief else TaskBrief(
                goal=effective_goal, direction="Continue the saved requester checkpoint with the validated user response.",
                expected_result="Continue the existing plan without re-routing the user's answer."))
            yield await emitter.emit(RuntimeEvent.status("interaction_resumed",
                interaction_id=resuming_interaction.id if resuming_interaction else None,
                requester=resuming_interaction.requester.model_dump(mode="json") if resuming_interaction else None,
                parent_entity_type="run", parent_entity_id=run_id_str), phase=OrchestrationPhase.PIPELINE)
        elif delegated:
            lookup = await MechanicalLookupService(self._session).lookup(
                request_text=effective_user_query, tenant_id=tenant_id,
            )
            decision = TurnPreflightDecision(route="planner", task_brief=TaskBrief(
                goal=effective_goal,
                direction="Carry out the delegated task using the available tools.",
                expected_result="Return the outcome of the delegated task.",
            ))
        else:
            preflight_started = True
            yield await emitter.emit(
                RuntimeEvent.orchestrator_start(
                    orchestrator_id=preflight_id,
                    run_id=run_id_str,
                    role="turn_preflight",
                    limits=serialize_limits(preflight_limits),
                ),
                phase=OrchestrationPhase.PREFLIGHT,
            )
            preflight_started_at = asyncio.get_running_loop().time()
            preflight_budget_payload = budget_registry.emit_snapshot(preflight_id, reason="init") or {}
            yield await emitter.emit(RuntimeEvent.budget_snapshot(
                entity_type="orchestrator", entity_id=preflight_id, parent_entity_id=run_id_str,
                own=preflight_budget_payload.get("own", {}), limits=preflight_budget_payload.get("limits"),
                delta={}, reason="init", at_ms=preflight_budget_payload.get("at_ms"),
            ), phase=OrchestrationPhase.PREFLIGHT)
            try:
                async def prepare_preflight() -> tuple[dict[str, Any], TurnPreflightDecision]:
                    lookup = dict(resuming_interaction.checkpoint.get("mechanical_lookup") or {}) if resuming_interaction else await MechanicalLookupService(self._session).lookup(
                        request_text=effective_user_query, tenant_id=tenant_id,
                    )
                    decision = await TurnPreflight(session=self._session, llm_client=self._assembler._llm_client).decide(
                        user_request=effective_goal if resuming_interaction else effective_user_query,
                        mechanical_lookup=lookup,
                        ctx=ctx,
                        facts_context=turn_mem.planner_memory_context,
                        project_context=turn_mem.project_context,
                        chat_context=chat_context,
                        recent_dialogue=recent_dialogue,
                        attachments=list(request.attachments or []),
                        continuation=continuation_state,
                        routing_recommendation=root_route_recommendation,
                        chat_id=chat_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        sandbox_overrides=request.sandbox_overrides,
                        trace_parent_entity_id=preflight_id,
                        event_sink=lambda event: emitter.emit(event, phase=OrchestrationPhase.PREFLIGHT),
                        budget_registry=budget_registry,
                        budget_entity_id=preflight_id,
                    )
                    return lookup, decision

                lookup, decision = await _run_preflight_phase(preflight_limits.wall_time_ms, prepare_preflight)
            except asyncio.CancelledError:
                yield await emitter.emit(
                    RuntimeEvent.orchestrator_end(
                        orchestrator_id=preflight_id, run_id=run_id_str, status="cancelled",
                        duration_ms=int((asyncio.get_running_loop().time() - preflight_started_at) * 1000),
                    ),
                    phase=OrchestrationPhase.PREFLIGHT,
                )
                raise
            except Exception as exc:  # conservative compatibility fallback
                runtime_state.set_lifecycle_status("failed")
                logger.error("TurnPreflight unavailable; planner route is blocked: %s", exc)
                await self._session.rollback()
                preflight_budget_payload = budget_registry.emit_snapshot(preflight_id, reason="failed") or {}
                yield await emitter.emit(RuntimeEvent.budget_snapshot(
                    entity_type="orchestrator", entity_id=preflight_id, parent_entity_id=run_id_str,
                    own=preflight_budget_payload.get("own", {}), limits=preflight_budget_payload.get("limits"),
                    delta={}, reason="failed", at_ms=preflight_budget_payload.get("at_ms"),
                ), phase=OrchestrationPhase.PREFLIGHT)
                yield await emitter.emit(
                    RuntimeEvent.orchestrator_end(
                        orchestrator_id=preflight_id, run_id=run_id_str, status="failed",
                        duration_ms=int((asyncio.get_running_loop().time() - preflight_started_at) * 1000),
                    ),
                    phase=OrchestrationPhase.PREFLIGHT,
                )
                from app.runtime.orchestrator import _context_failure_event
                if isinstance(exc, BudgetExceededError):
                    context_failure = RuntimeEvent.error(
                        str(exc), recoverable=False, retryable=False,
                        error_code="budget_exceeded",
                        user_message="Достигнут лимит TurnPreflight. Сузьте запрос или увеличьте лимит роли.",
                        source="runtime_budget",
                    )
                elif isinstance(exc, TimeoutError):
                    context_failure = RuntimeEvent.error(
                        "TurnPreflight exceeded its phase time limit",
                        recoverable=False, retryable=True,
                        error_code="orchestrator_phase_timeout",
                        user_message="TurnPreflight превысил лимит времени; планировщик не запускался. Повторите запрос позже.",
                        source="runtime_budget",
                    )
                else:
                    context_failure = _context_failure_event(exc)
                if context_failure is not None:
                    runtime_state.final_error = str(context_failure.data.get("user_message"))
                    context_failure.data.update(parent_entity_type="orchestrator", parent_entity_id=preflight_id)
                    yield await emitter.emit(context_failure, phase=OrchestrationPhase.PREFLIGHT)
                else:
                    yield await emitter.emit(
                        RuntimeEvent.error(
                            "Turn preflight is unavailable",
                            recoverable=True,
                            error_code="turn_preflight_unavailable",
                            retryable=True,
                            user_message=(
                                "Не удалось определить маршрут запроса. Планировщик не запускался; "
                                "повторите запрос позже."
                            ),
                            source="turn_preflight",
                            parent_entity_type="orchestrator",
                            parent_entity_id=preflight_id,
                        ),
                        phase=OrchestrationPhase.PREFLIGHT,
                    )
                yield await emitter.emit(
                    RuntimeEvent.stop(
                        reason=PipelineStopReason.FAILED.value,
                        run_id=run_id_str,
                        message="TurnPreflight unavailable; planner was not invoked",
                    ),
                    phase=OrchestrationPhase.PIPELINE,
                )
                yield await emitter.emit(
                    RuntimeEvent.run_end(run_id=run_id_str, status=PipelineStopReason.FAILED.value),
                    phase=OrchestrationPhase.PIPELINE,
                )
                return

        effective_scope_context = await _turn_scope_context(self._session, base_scope_context, decision, lookup)
        turn_mem.project_context = _project_context_payload(effective_scope_context, turn_mem.project_context)
        fresh_evidence_ids = {
            runtime_state.run_context.add_evidence(record["tool"], record.get("arguments") or {}, record["result"])
            for record in decision.memory_tool_results if (record.get("result") or {}).get("success", False)
        }
        available_ids = {item.ref.artifact_id for item in runtime_state.attachment_contexts}
        direct_grounding = None
        if decision.synthesis_brief is not None:
            brief = decision.synthesis_brief
            direct_question = effective_goal if resuming_interaction else effective_user_query
            direct_grounding = validate_direct_grounding(
                brief, user_request=direct_question, run_context=runtime_state.run_context,
                scope_keys=effective_scope_context.keys, facts_context=turn_mem.planner_memory_context,
                artifact_ids=available_ids, fresh_evidence_ids=fresh_evidence_ids,
                tool_results=decision.memory_tool_results, mechanical_lookup=lookup,
                runtime_answer=decision._runtime_answer,
            )
            if direct_grounding.failure:
                synthesis = brief.synthesis_brief
                invalid = direct_grounding.invalid_refs
                decision = TurnPreflight._planner_handoff(
                    direct_question, decision, reason=direct_grounding.failure, selection=decision.scope_selection,
                )
                task_brief = decision.task_brief
                assert task_brief is not None
                handoff_synthesis = synthesis.model_copy(update={
                    "user_question": direct_question,
                    "planned_work": task_brief.direction,
                    "purpose": task_brief.expected_result,
                    "answer_requirements": "Соблюдай требования к ответу из исходного запроса.",
                    "evidence_refs": [ref for ref in synthesis.evidence_refs if ref not in invalid],
                    "message_refs": [ref for ref in synthesis.message_refs if ref not in invalid],
                    "artifact_refs": [ref for ref in synthesis.artifact_refs if ref not in invalid],
                    "fact_refs": [ref for ref in synthesis.fact_refs if ref not in invalid],
                })
                decision.task_brief = task_brief.model_copy(update={
                    "evidence_refs": handoff_synthesis.evidence_refs,
                    "message_refs": handoff_synthesis.message_refs,
                    "synthesis_brief": handoff_synthesis,
                })
        if not resume_graph:
            proposed_route = getattr(decision, "_proposed_route", None)
            route_reason = (
                "preflight_deterministic" if proposed_route is None
                else "model_selected" if proposed_route == decision.route
                else "runtime_reroute"
            )
            yield await emitter.emit(RuntimeEvent.preflight_route_decision(
                preflight_id=preflight_id,
                run_id=run_id_str,
                proposed_route=proposed_route,
                effective_route=decision.route,
                reason=route_reason,
                detail=getattr(decision, "_reroute_reason", None),
                policy_recommendation_id=(
                    root_route_recommendation.recommendation_id
                    if root_route_recommendation is not None else None
                ),
                policy_disposition=_policy_disposition(root_route_recommendation, decision.route),
                reason_code=_policy_route_reason_code(root_route_recommendation, decision.route),
            ), phase=OrchestrationPhase.PREFLIGHT)
        yield await emitter.emit(RuntimeEvent.status(
            "memory_scope_selected", route=decision.route,
            scope_context=effective_scope_context.model_payload(),
        ), phase=OrchestrationPhase.PREFLIGHT)
        ctx.extra["memory_search_scope_keys"] = turn_mem.project_context["scope_context"]["keys"]
        ctx.extra["project_context"] = turn_mem.project_context
        ctx.extra["memory_execution_context"] = turn_mem.project_context["execution_context"]
        runtime_state.run_context.artifact_descriptions.update({item.artifact_id: item.description
            for item in decision.artifact_descriptions if item.artifact_id in available_ids})
        if request.chat_id:
            from app.services.chat_artifact_reference_service import ChatArtifactReferenceService
            representation_ids = {item.ref.artifact_id: item.representation_id
                                  for item in runtime_state.attachment_contexts}
            representation_ids.update({
                str(item.data.get("artifact_id")): item.data.get("representation_id")
                for item in runtime_state.run_context.evidence
                if item.tool in {"file.read", "file.data.read", "file.data.search"} and item.data.get("artifact_id")
            })
            artifact_service = ChatArtifactReferenceService(self._session)
            for item in decision.artifact_descriptions:
                if (item.artifact_id in available_ids and item.description
                        and representation_ids.get(item.artifact_id)):
                    await artifact_service.set_description(
                        artifact_id=item.artifact_id, chat_id=request.chat_id,
                        owner_id=request.user_id, description=item.description,
                        representation_id=representation_ids.get(item.artifact_id),
                    )
        if decision.task_brief:
            runtime_state.run_context.task_brief = decision.task_brief.model_dump(mode="json")
            runtime_state.run_context.goal = decision.task_brief.goal
            runtime_state.run_context.constraints = list(decision.task_brief.constraints)
        if decision.synthesis_brief:
            runtime_state.run_context.answer_requirements = decision.synthesis_brief.synthesis_brief.answer_requirements
        if request.chat_id:
            await RuntimeRunContextService(self._session).save(run_id=run_id_str,
                chat_id=request.chat_id, owner_id=request.user_id, branch_id=branch_id,
                context=runtime_state.run_context)


        if preflight_started:
            preflight_budget_payload = budget_registry.emit_snapshot(preflight_id, reason=decision.route) or {}
            yield await emitter.emit(RuntimeEvent.budget_snapshot(
                entity_type="orchestrator", entity_id=preflight_id, parent_entity_id=run_id_str,
                own=preflight_budget_payload.get("own", {}), limits=preflight_budget_payload.get("limits"),
                delta={}, reason=decision.route, at_ms=preflight_budget_payload.get("at_ms"),
            ), phase=OrchestrationPhase.PREFLIGHT)
            yield await emitter.emit(
                RuntimeEvent.orchestrator_end(
                    orchestrator_id=preflight_id,
                    run_id=run_id_str,
                    status=decision.route,
                    duration_ms=int((asyncio.get_running_loop().time() - preflight_started_at) * 1000),
                ),
                phase=OrchestrationPhase.PREFLIGHT,
            )
        if decision.route == "clarify":
            clarification = decision.clarification
            assert clarification is not None
            require_interaction_allowed(ctx, "turn_preflight")
            interaction = RuntimeInteraction.create(
                InteractionQuestion(question=clarification.question, response_type=clarification.response_type),
                InteractionRequester(stage="turn_preflight", entity_id=preflight_id),
                checkpoint={"mechanical_lookup": lookup, "memory_tool_results": decision.memory_tool_results})
            clarification_context = dict(clarification.context)
            clarification_context["interaction"] = interaction.model_dump(mode="json")
            # A TurnPreflight clarification intentionally has no persisted
            # plan. Preserve its original goal in the generic continuation
            # payload so the standard resume endpoint can recreate a root
            # checkpoint without querying PlanStore.
            clarification_context["question"] = clarification.question
            clarification_context["clarification_history"] = continuation_state.get("clarification_history", [])
            clarification_context["original_goal"] = effective_goal
            clarification_context["preflight_route"] = "clarify"
            yield await emitter.emit(
                RuntimeEvent.waiting_input(
                    clarification.question, run_id=run_id_str, entity_id=interaction.id,
                    parent_entity_type="orchestrator", parent_entity_id=preflight_id,
                    interaction_kind="confirm" if clarification.response_type == "boolean" else "clarify",
                ),
                phase=OrchestrationPhase.PREFLIGHT,
            )
            yield await emitter.emit(
                RuntimeEvent.stop(reason=interaction.reason, run_id=run_id_str,
                                  question=clarification.question, context=clarification_context),
                phase=OrchestrationPhase.PIPELINE,
            )
            runtime_state.set_lifecycle_status(
                "waiting_confirmation" if interaction.reason == PipelineStopReason.WAITING_CONFIRMATION.value
                else "waiting_input"
            )
            await self._apply_chat_context_outcome(
                request=request, runtime_state=runtime_state, branch_id=branch_id,
                terminal_state=interaction.reason, project_context=turn_mem.project_context,
                clarification={"question": clarification.question, "message": clarification_context.get("message")},
                term_bindings=lookup.get("glossary") or [],
            )
            yield await emitter.emit(RuntimeEvent.run_end(run_id=run_id_str, status=interaction.reason), phase=OrchestrationPhase.PIPELINE)
            return
        turn_mem.preflight_candidates = [
            candidate.model_dump(mode="json") for candidate in decision.memory_candidates
        ]
        if decision.route == "synthesis":
            brief = decision.synthesis_brief
            assert brief is not None and direct_grounding is not None
            selected_run_context = direct_grounding.run_context
            selected_run_context["answer_requirements"] = brief.synthesis_brief.answer_requirements
            direct_sources = _sources_from_selected_evidence(selected_run_context)
            direct_context = {
                "user_question": effective_goal if resuming_interaction else effective_user_query,
                "synthesis_brief": brief.synthesis_brief.model_dump(mode="json"),
                "grounding": brief.grounding,
                "direct_answer_draft": direct_grounding.answer_draft or brief.answer_draft,
                "plan_outline": [], "resolution_decisions": [], "completed_task_reports": [],
                    "limitations": [], "artifacts": [item.ref.model_dump(mode="json") for item in runtime_state.attachment_contexts
                    if item.ref.artifact_id in brief.synthesis_brief.artifact_refs], "sources": direct_sources,
                "memory_context": [*direct_grounding.facts, *(
                    item for item in turn_mem.planner_memory_context if item.get("scope") == "runtime"
                )],
                "memory_candidates": turn_mem.preflight_candidates,
                "run_context": selected_run_context,
                "scope_context": effective_scope_context.model_payload(),
                "execution_context": turn_mem.project_context["execution_context"],
            }
            if direct_grounding.memory_search_status:
                direct_context["memory_search_status"] = direct_grounding.memory_search_status
            if decision._runtime_answer:
                direct_context["runtime_confirmation"] = brief.answer_draft
            synthesis_id: str | None = None
            try:
                async for event in stream_synthesis_with_deadline(
                    self._assembler.synthesizer,
                    runtime_state=runtime_state, run_id=run_id, synthesis_context=direct_context, ctx=ctx,
                    model=request.model, platform_config=platform.config,
                    logging_level=run_logging_level,
                    sandbox_overrides=request.sandbox_overrides,
                    budget_registry=budget_registry,
                    budget_resolver=budget_resolver,
                ):
                    if event.type == RuntimeEventType.SYNTHESIS_START:
                        synthesis_id = str(event.data.get("entity_id") or "") or None
                    yield await emitter.emit(event, phase=OrchestrationPhase.SYNTHESIS)
            except TimeoutError:
                runtime_state.final_answer = None
                runtime_state.final_error = "Synthesizer exceeded its phase time limit"
                yield await emitter.emit(RuntimeEvent.error(
                    runtime_state.final_error, recoverable=False, retryable=True,
                    error_code="orchestrator_phase_timeout",
                    user_message="Синтезатор превысил лимит времени фазы. Повторите запрос позже.",
                    source="runtime_budget", parent_entity_type="run", parent_entity_id=run_id_str,
                ), phase=OrchestrationPhase.SYNTHESIS)
                if synthesis_id:
                    yield await emitter.emit(RuntimeEvent.synthesis_end(
                        synthesis_id=synthesis_id, run_id=run_id_str, status="failed",
                    ), phase=OrchestrationPhase.SYNTHESIS)
            except BudgetExceededError as exc:
                runtime_state.final_answer = None
                runtime_state.final_error = str(exc)
                yield await emitter.emit(RuntimeEvent.error(
                    str(exc), recoverable=False, retryable=False,
                    error_code="budget_exceeded",
                    user_message="Достигнут лимит синтезатора. Сузьте запрос или увеличьте лимит роли.",
                    source="runtime_budget", parent_entity_type="run", parent_entity_id=run_id_str,
                ), phase=OrchestrationPhase.SYNTHESIS)
                if synthesis_id:
                    yield await emitter.emit(RuntimeEvent.synthesis_end(
                        synthesis_id=synthesis_id, run_id=run_id_str, status="failed",
                    ), phase=OrchestrationPhase.SYNTHESIS)
            except Exception:
                logger.exception("Direct synthesis failed", extra={"run_id": run_id_str})
                runtime_state.final_answer = None
                runtime_state.final_error = "Direct synthesis failed"
                yield await emitter.emit(RuntimeEvent.error(
                    runtime_state.final_error, recoverable=True, retryable=True,
                    error_code="synthesis_failed",
                    user_message="Не удалось подготовить ответ. Повторите запрос позже.",
                    source="synthesizer", parent_entity_type="run", parent_entity_id=run_id_str,
                ), phase=OrchestrationPhase.SYNTHESIS)
                if synthesis_id:
                    yield await emitter.emit(RuntimeEvent.synthesis_end(
                        synthesis_id=synthesis_id, run_id=run_id_str, status="failed",
                    ), phase=OrchestrationPhase.SYNTHESIS)
            if runtime_state.final_answer:
                runtime_state.set_lifecycle_status("completed")
                await_background_tail = bool(getattr(request, "await_background_tail", True))
                if await_background_tail:
                    async for memory_ev in self._finalize_memory(
                        turn_mem=turn_mem, runtime_state=runtime_state, request=request,
                        stop_reason=PipelineStopReason.COMPLETED, emitter=emitter,
                        logging_level=run_logging_level,
                    ):
                        yield memory_ev
                else:
                    await self._apply_chat_context_outcome(
                        request=request, runtime_state=runtime_state, branch_id=branch_id,
                        terminal_state="completed", project_context=turn_mem.project_context,
                        term_bindings=lookup.get("glossary") or [])
                    ctx.extra["runtime_terminal_delegated"] = True
                    tail_task = self._dispatch_chat_post_final_tail(
                        turn_mem=turn_mem, runtime_state=runtime_state, request=request,
                        stop_reason=PipelineStopReason.COMPLETED, emitter=emitter,
                        branch_id=branch_id,
                        project_context=turn_mem.project_context,
                        term_bindings=lookup.get("glossary") or [],
                        session_factory=ctx.get_runtime_deps().session_factory,
                        start_event=ctx.extra.get("chat_post_final_tail_ready"),
                        logging_level=run_logging_level,
                    )
                    ctx.extra["chat_post_final_tail_task"] = tail_task
                    # The user-visible chat stream ends on synthesizer FINAL.
                    # Fact writeback and run observability continue detached.
                    return
                await self._apply_chat_context_outcome(
                    request=request, runtime_state=runtime_state, branch_id=branch_id,
                    terminal_state="completed", project_context=turn_mem.project_context,
                    term_bindings=lookup.get("glossary") or [],
                )
                yield await emitter.emit(RuntimeEvent.run_end(run_id=run_id_str, status="completed"), phase=OrchestrationPhase.PIPELINE)
            else:
                runtime_state.set_lifecycle_status("failed")
                yield await emitter.emit(RuntimeEvent.run_end(run_id=run_id_str, status="failed"), phase=OrchestrationPhase.PIPELINE)
            return
        planner_limits = await budget_resolver.resolve_orchestrator("planner", request.sandbox_overrides)
        ctx.extra["planner_phase_limits"] = planner_limits
        planner_prompt = ""
        planner_model = None
        try:
            from app.runtime.planner.graph_planner import GraphPlanner

            role_config = await SystemLLMRoleService(self._session).get_role_config(SystemLLMRoleType.PLANNER)
            planner_override = ((request.sandbox_overrides or {}).get("role_overrides") or {}).get("planner")
            planner_prompt = GraphPlanner.compile_prompt(role_config, planner_override)
            planner_model = (planner_override.get("model") if isinstance(planner_override, dict) else None
                             ) or role_config.get("model")
            ctx.extra["planner_role_config"] = role_config
        except Exception:
            logger.warning("planner_role_snapshot_unavailable", exc_info=True)

        preflight_task_brief: dict[str, Any] = {}
        if decision.route == "planner" and decision.task_brief is not None:
            effective_goal = decision.task_brief.goal
            runtime_state.goal = effective_goal
            preflight_task_brief = decision.task_brief.model_dump(mode="json")
        planner_context_snapshot = compact_snapshot(
            inputs={"goal": effective_goal, "task_brief": preflight_task_brief or None},
            prompt=prompt_snapshot(planner_prompt, run_logging_level),
            limits=serialize_limits(planner_limits),
            rbac=planner_rbac_audit if isinstance(planner_rbac_audit, dict) else None,
            meta={
                "role": "planner", "model": planner_model or request.model,
                "execution_mode": execution_mode.value,
                "explicit_agent_slug": explicit_slug,
                "continuation": continuation_state or None,
                "preflight_direction": preflight_task_brief.get("direction"),
            },
        )
        memory_recall = MemoryRecallContext(
            resolved_terms=[], resolved_entities=[], relevant_projects=[],
            relevant_knowledge=[], applicable_rules=[], applicable_procedures=[],
            known_constraints=[], durable_facts=turn_mem.planner_memory_context, uncertainties=[],
            source_references=[], rag_required=False, rag_reasons=[],
        )
        yield await emitter.emit(
            RuntimeEvent.orchestrator_start(
                orchestrator_id=orchestrator_id,
                run_id=run_id_str,
                role="planner",
                context_snapshot=planner_context_snapshot,
            ),
            phase=OrchestrationPhase.PLANNER,
        )
        question_answer_event = _build_question_answer_event(
            run_id=run_id_str,
            orchestrator_id=orchestrator_id,
            checkpoint=resume_checkpoint,
        )
        if question_answer_event is not None and answered_interaction is None:
            yield await emitter.emit(
                question_answer_event,
                phase=OrchestrationPhase.PLANNER,
            )

        ctx.extra["runtime_budget_registry"] = budget_registry
        ctx.extra["runtime_budget_resolver"] = budget_resolver
        run_budget_payload = budget_registry.emit_snapshot(run_id_str, reason="init") or {}
        yield await emitter.emit(
            RuntimeEvent.budget_snapshot(
                entity_type="run",
                entity_id=run_id_str,
                parent_entity_id=None,
                own=run_budget_payload.get("own", {}),
                limits=run_budget_payload.get("limits"),
                delta={},
                reason="init",
                at_ms=run_budget_payload.get("at_ms"),
            ),
            phase=OrchestrationPhase.PIPELINE,
        )

        # --- Planning (single decision engine) --------------------------
        planning_stage = self._assembler.build_graph_planning_stage(
            # One initial iteration plus the configured iteration limit. This is
            # a loop guard, not a graph-size/task-count limit.
            max_steps=run_limits_v2.iterations or 1,
        )
        agent_lifecycles: dict[str, RuntimeEventLogger] = {}
        async for phased in planning_stage.run(
            runtime_state=runtime_state,
            request=request,
            ctx=ctx,
            user_id=user_id,
            tenant_id=tenant_id,
            available_agents=available_agents,
            platform_config=platform.config,
            planner_rbac_audit=planner_rbac_audit,
            planner_memory_context=turn_mem.planner_memory_context,
            task_brief=preflight_task_brief,
            durable_memory_snapshot=turn_mem.durable_snapshot,
            orchestrator_id=orchestrator_id,
            runtime_limits=serialize_limits(run_limits_v2.as_entity_limits()),
        ):
            event = phased.event
            lifecycle_logger = emitter
            if not sandbox_run and event.type in {RuntimeEventType.AGENT_START, RuntimeEventType.AGENT_END}:
                execution_id = str(event.data["entity_id"])
                if event.type is RuntimeEventType.AGENT_START:
                    from app.models.agent import Agent
                    agent = await self._session.scalar(select(Agent).where(Agent.slug == event.data.get("agent_slug")))
                    level = RuntimeLoggingLevel.parse(agent.logging_level if agent else None)
                    if agent is not None:
                        event.data["agent_type"] = agent.agent_type
                    lifecycle_logger = emitter.for_entity(
                        entity_type="agent_execution", entity_id=execution_id,
                        parent_entity_type=event.data.get("parent_entity_type"),
                        parent_entity_id=event.data.get("parent_entity_id"), level=level,
                    )
                    agent_lifecycles[execution_id] = lifecycle_logger
                else:
                    lifecycle_logger = agent_lifecycles.pop(execution_id, emitter)
            yield await lifecycle_logger.emit(event, phase=phased.phase)

        persisted_project_context = dict(ctx.extra.get("project_context") or {})
        if persisted_project_context.get("scope_context"):
            turn_mem.project_context = _project_context_payload(
                EffectiveScopeContext.model_validate(persisted_project_context["scope_context"]),
                persisted_project_context,
            )
        assert planning_stage.outcome is not None
        planning_outcome = planning_stage.outcome
        await_background_tail = bool(getattr(request, "await_background_tail", True))

        if planning_outcome.kind in (
            GraphPlanningOutcomeKind.PAUSED,
            GraphPlanningOutcomeKind.FAILED,
        ):
            terminal_status = (planning_outcome.stop_reason.value if planning_outcome.stop_reason else "failed")
            runtime_state.set_lifecycle_status(
                terminal_status if terminal_status in {"waiting_input", "waiting_confirmation", "waiting_timer"} else "failed"
            )
            yield await emitter.emit(
                RuntimeEvent.orchestrator_end(
                    orchestrator_id=orchestrator_id,
                    run_id=run_id_str,
                    status=terminal_status,
                ),
                phase=OrchestrationPhase.PLANNER,
            )
            if planning_outcome.kind == GraphPlanningOutcomeKind.PAUSED:
                # A paused run must stop the user-visible stream immediately.
                # There is no synthesized response to persist yet.
                yield await emitter.emit(
                    RuntimeEvent.stop(
                        reason=terminal_status,
                        run_id=run_id_str,
                        question=planning_outcome.pause_question,
                        message=planning_outcome.pause_message,
                        action=(
                            {"kind": "confirm", **(planning_outcome.pause_context or {})}
                            if terminal_status == PipelineStopReason.WAITING_CONFIRMATION.value
                            else None
                        ),
                        context=planning_outcome.pause_context,
                    ),
                    phase=OrchestrationPhase.PIPELINE,
                )
            else:
                # Synthesis already emitted its concrete safe error. Other
                # graph failures still need one transport-level error.
                if not runtime_state.final_error and not runtime_state.final_answer:
                    yield await emitter.emit(
                        RuntimeEvent.error(
                            "Runtime execution failed",
                            recoverable=True,
                            error_code="runtime_execution_failed",
                            retryable=True,
                            user_message=(
                                "Во время выполнения запроса возникли временные проблемы. "
                                "Попробуйте повторить запрос позже."
                            ),
                            source="runtime",
                            parent_entity_type="run",
                            parent_entity_id=run_id_str,
                        ),
                        phase=OrchestrationPhase.PIPELINE,
                    )
            await self._apply_chat_context_outcome(
                request=request, runtime_state=runtime_state, branch_id=branch_id,
                terminal_state=("waiting_confirmation" if terminal_status == PipelineStopReason.WAITING_CONFIRMATION.value else "waiting_input" if terminal_status == PipelineStopReason.WAITING_INPUT.value else "waiting_timer" if terminal_status == PipelineStopReason.WAITING_TIMER.value else "failed"),
                project_context=turn_mem.project_context,
                clarification={"question": planning_outcome.pause_question, "message": planning_outcome.pause_message} if planning_outcome.kind == GraphPlanningOutcomeKind.PAUSED else None,
                term_bindings=lookup.get("glossary") or [],
            )
            yield await emitter.emit(
                RuntimeEvent.run_end(run_id=run_id_str, status=terminal_status),
                phase=OrchestrationPhase.PIPELINE,
            )
            return

        # The terminal synthesis checkpoint already emitted FINAL. Chat must
        # not publish any further pipeline events; sandbox keeps this tail in
        # its observed lifecycle.
        if await_background_tail:
            runtime_state.set_lifecycle_status("completed")
            yield await emitter.emit(
                RuntimeEvent.orchestrator_end(
                    orchestrator_id=orchestrator_id,
                    run_id=run_id_str,
                    status="completed",
                ),
                phase=OrchestrationPhase.PLANNER,
            )
            self._dispatch_memory_evidence_feedback(
                recall_item=memory_recall.as_item(), runtime_state=runtime_state, tenant_id=tenant_id,
            )
            await self._apply_chat_context_outcome(
                request=request, runtime_state=runtime_state, branch_id=branch_id,
                terminal_state="completed", project_context=turn_mem.project_context,
                term_bindings=lookup.get("glossary") or [],
            )
            # Sandbox/trace mode consumes the full runtime tail after final answer.
            async for memory_ev in self._finalize_memory(
                turn_mem=turn_mem,
                runtime_state=runtime_state,
                request=request,
                stop_reason=planning_outcome.stop_reason,
                emitter=emitter,
                budget_resolver=budget_resolver,
                logging_level=run_logging_level,
            ):
                yield memory_ev
            yield await emitter.emit(
                RuntimeEvent.run_end(
                    run_id=run_id_str,
                    status=planning_outcome.stop_reason.value if planning_outcome.stop_reason else "completed",
                ),
                phase=OrchestrationPhase.PIPELINE,
            )
        else:
            # Chat mode ends the user stream on FINAL. Its post-final work
            # runs with a separate session and can never fail that stream.
            runtime_state.set_lifecycle_status("completed")
            await self._apply_chat_context_outcome(
                request=request, runtime_state=runtime_state, branch_id=branch_id,
                terminal_state="completed", project_context=turn_mem.project_context,
                term_bindings=lookup.get("glossary") or [])
            ctx.extra["runtime_terminal_delegated"] = True
            tail_task = self._dispatch_chat_post_final_tail(
                turn_mem=turn_mem,
                runtime_state=runtime_state,
                request=request,
                stop_reason=planning_outcome.stop_reason,
                emitter=emitter,
                branch_id=branch_id,
                project_context=turn_mem.project_context,
                term_bindings=lookup.get("glossary") or [],
                session_factory=ctx.get_runtime_deps().session_factory,
                start_event=ctx.extra.get("chat_post_final_tail_ready"),
                terminal_orchestrator_id=orchestrator_id,
                recall_item=memory_recall.as_item(),
                recall_tenant_id=tenant_id,
                logging_level=run_logging_level,
            )
            ctx.extra["chat_post_final_tail_task"] = tail_task
            return

    async def _apply_chat_context_outcome(
        self,
        *,
        request: PipelineRequest,
        runtime_state: RuntimeTurnState,
        branch_id: str | None,
        terminal_state: str,
        project_context: dict[str, Any],
        clarification: dict[str, Any] | None = None,
        term_bindings: list[dict[str, Any]] | None = None,
    ) -> None:
        """Apply deterministic chat context without reading journal data.

        Context is optional for detached sandbox runs. Deterministic writes
        remain part of the owning chat transaction; unlike optional semantic
        compaction, reconciliation failure must abort final persistence.
        """
        if not request.chat_id or not request.chat_turn_id:
            return
        from app.services.runtime_run_context_service import RuntimeRunContextService
        await RuntimeRunContextService(self._session).save(
            run_id=str(runtime_state.run_id), chat_id=request.chat_id, owner_id=request.user_id,
            branch_id=branch_id, context=runtime_state.run_context)
        projection = RuntimeOutcomeProjector.project(
            runtime_state=runtime_state, chat_id=request.chat_id,
            chat_turn_id=request.chat_turn_id, terminal_state=terminal_state,
            project_context=project_context, clarification=clarification, term_bindings=term_bindings,
            user_message_id=request.chat_user_message_id,
            current_user_intent=runtime_state.current_user_query,
        )
        receipt = await self._assembler.chat_context_outcome_port.apply(
            projection=projection, expected_context_revision=request.expected_context_revision,
            branch_id=branch_id, owner_id=request.user_id, tenant_id=request.tenant_id,
        )
        logger.info("chat_context_reconciled", extra={
            "chat_id": request.chat_id, "chat_turn_id": request.chat_turn_id,
            "run_id": str(runtime_state.run_id), "revision": receipt.revision,
            "applied_count": receipt.applied_count, "skipped_count": receipt.skipped_count,
        })

    @staticmethod
    def _dispatch_memory_evidence_feedback(
        *, recall_item: dict[str, Any], runtime_state: RuntimeTurnState, tenant_id: UUID,
    ) -> None:
        """Queue trust feedback after the response path; never delay the user."""
        if not recall_item.get("rag_required"):
            return
        memory_item_ids = list(dict.fromkeys(
            str(item.get("memory_item_id") or "").strip()
            for group in ("relevant_knowledge", "applicable_rules", "applicable_procedures", "known_constraints")
            for item in recall_item.get(group) or []
            if isinstance(item, dict) and str(item.get("memory_item_id") or "").strip()
        ))
        claim_ids = list(dict.fromkeys(
            str(claim_id).strip()
            for group in ("relevant_knowledge", "applicable_rules", "applicable_procedures", "known_constraints")
            for item in recall_item.get(group) or []
            if isinstance(item, dict)
            for claim_id in item.get("claim_ids") or []
            if str(claim_id).strip()
        ))
        selected_claim_ids_by_item = {
            str(item.get("memory_item_id")): str(item.get("selected_claim_id"))
            for group in ("relevant_knowledge", "applicable_rules", "applicable_procedures", "known_constraints")
            for item in recall_item.get(group) or []
            if isinstance(item, dict)
            and str(item.get("memory_item_id") or "").strip()
            and str(item.get("selected_claim_id") or "").strip()
        }
        if not memory_item_ids or not claim_ids:
            return
        from app.runtime.memory.evidence_feedback import bounded_document_evidence
        from app.runtime.memory.tool_ledger import canonical_operation_name
        from app.workers.tasks_memory import evaluate_memory_rag_evidence
        for entry in runtime_state.tool_ledger.entries:
            if (
                entry.status != "succeeded"
                or canonical_operation_name(entry.operation) != "collection.document.search"
                or entry.result_data is None
            ):
                continue
            evidence = bounded_document_evidence(entry.result_data)
            if not evidence:
                continue
            try:
                evaluate_memory_rag_evidence.delay({
                    "tenant_id": str(tenant_id), "tool_call_id": entry.call_id,
                    "memory_item_ids": memory_item_ids,
                    "claim_ids": claim_ids,
                    "selected_claim_ids_by_item": selected_claim_ids_by_item,
                    "evidence": evidence,
                })
            except Exception:  # feedback is best effort and must not affect a completed turn
                logger.warning("Failed to queue memory evidence feedback", exc_info=True)

    @staticmethod
    def _apply_sandbox_overrides(request: PipelineRequest, ctx: ToolContext) -> None:
        """Apply sandbox overrides from request into ToolContext as the canonical path."""
        request_overrides = dict(request.sandbox_overrides or {})
        budget_override = request_overrides.get("budget")
        if isinstance(budget_override, dict):
            canonical_budget: dict[str, int] = {}
            for src_key, dst_key in (
                ("planner_iterations", "max_planner_iterations"),
                ("max_planner_iterations", "max_planner_iterations"),
                ("agent_steps", "max_agent_steps"),
                ("max_agent_steps", "max_agent_steps"),
                ("tool_calls", "max_tool_calls_total"),
                ("max_tool_calls_total", "max_tool_calls_total"),
                ("retries", "max_retries"),
                ("max_retries", "max_retries"),
                ("wall_time_ms", "max_wall_time_ms"),
                ("max_wall_time_ms", "max_wall_time_ms"),
                ("tool_timeout_ms", "per_tool_timeout_ms"),
                ("per_tool_timeout_ms", "per_tool_timeout_ms"),
                ("max_steps_without_success", "max_steps_without_success"),
                ("loop_threshold", "loop_threshold"),
            ):
                value = budget_override.get(src_key)
                if isinstance(value, int):
                    canonical_budget[dst_key] = value
            if canonical_budget:
                runtime_budget = request_overrides.get("runtime_budget")
                merged_runtime_budget = dict(runtime_budget) if isinstance(runtime_budget, dict) else {}
                merged_runtime_budget.update(canonical_budget)
                request_overrides["runtime_budget"] = merged_runtime_budget
        if not request_overrides:
            return

        if hasattr(ctx, "get_runtime_deps") and hasattr(ctx, "set_runtime_deps"):
            deps = ctx.get_runtime_deps()
            merged: dict = {}
            if isinstance(getattr(deps, "sandbox_overrides", None), dict):
                merged.update(deps.sandbox_overrides)
            merged.update(request_overrides)
            deps.sandbox_overrides = merged
            ctx.set_runtime_deps(deps)
            return

        current = dict((getattr(ctx, "extra", {}) or {}).get("sandbox_overrides") or {})
        current.update(request_overrides)
        if not hasattr(ctx, "extra") or ctx.extra is None:
            ctx.extra = {}
        ctx.extra["sandbox_overrides"] = current

    # ------------------------------------------------------------------ #
    # Internal helpers                                                   #
    # ------------------------------------------------------------------ #

    def _dispatch_chat_post_final_tail(
        self,
        *,
        turn_mem: TurnMemory,
        runtime_state: RuntimeTurnState,
        request: PipelineRequest,
        stop_reason: PipelineStopReason | None,
        emitter: RuntimeEventLogger,
        branch_id: str | None,
        project_context: dict[str, Any],
        term_bindings: list[dict[str, Any]],
        session_factory: Any | None,
        start_event: asyncio.Event | None,
        terminal_orchestrator_id: str | None = None,
        recall_item: dict[str, Any] | None = None,
        recall_tenant_id: UUID | None = None,
        logging_level: Optional[str] = None,
    ) -> asyncio.Task[None]:
        """Detach non-user-visible work after a chat synthesis FINAL.

        A streaming request owns the session used to synthesize and persist the
        assistant message.  Reusing it in a detached coroutine would race that
        persistence (and can run after FastAPI closes the request session), so
        the tail always opens its own session.
        """
        factory = session_factory
        if factory is None:
            from app.core.db import get_session_factory
            factory = get_session_factory()

        task = asyncio.create_task(
            self._run_chat_post_final_tail(
                session_factory=factory,
                turn_mem=turn_mem,
                runtime_state=runtime_state,
                request=request,
                stop_reason=stop_reason or PipelineStopReason.COMPLETED,
                emitter=emitter,
                branch_id=branch_id,
                project_context=project_context,
                term_bindings=term_bindings,
                start_event=start_event,
                terminal_orchestrator_id=terminal_orchestrator_id,
                recall_item=recall_item,
                recall_tenant_id=recall_tenant_id,
                logging_level=logging_level,
            ),
            name=f"chat-runtime-tail:{runtime_state.run_id}",
        )
        self._chat_tail_tasks.add(task)

        def _finished(completed: asyncio.Task[None]) -> None:
            self._chat_tail_tasks.discard(completed)
            if completed.cancelled():
                logger.warning("chat_runtime_tail_cancelled", extra={"run_id": str(runtime_state.run_id)})
                return
            try:
                completed.result()
            except Exception:
                logger.exception("chat_runtime_tail_failed", extra={"run_id": str(runtime_state.run_id)})

        task.add_done_callback(_finished)
        return task

    async def _run_chat_post_final_tail(
        self,
        *,
        session_factory: Any,
        turn_mem: TurnMemory,
        runtime_state: RuntimeTurnState,
        request: PipelineRequest,
        stop_reason: PipelineStopReason,
        emitter: RuntimeEventLogger,
        branch_id: str | None,
        project_context: dict[str, Any],
        term_bindings: list[dict[str, Any]],
        start_event: asyncio.Event | None,
        terminal_orchestrator_id: str | None,
        recall_item: dict[str, Any] | None,
        recall_tenant_id: UUID | None,
        logging_level: Optional[str],
    ) -> None:
        """Complete chat-only tail without coupling it to SSE delivery."""
        tail_error: Exception | None = None
        if recall_item is not None and recall_tenant_id is not None:
            self._dispatch_memory_evidence_feedback(
                recall_item=recall_item,
                runtime_state=runtime_state,
                tenant_id=recall_tenant_id,
            )
        try:
            async with session_factory() as tail_session:
                tail_pipeline = RuntimePipeline(session=tail_session, llm_client=self._llm_client)
                try:
                    async for _ in tail_pipeline._finalize_memory(
                        turn_mem=turn_mem,
                        runtime_state=runtime_state,
                        request=request,
                        stop_reason=stop_reason,
                        emitter=emitter,
                        budget_resolver=BudgetResolver(tail_session),
                        logging_level=logging_level,
                        session_factory=session_factory,
                        start_event=start_event,
                        terminal_orchestrator_id=terminal_orchestrator_id,
                    ):
                        pass
                except Exception as exc:  # Defensive: _finalize_memory is best effort itself.
                    tail_error = tail_error or exc
                    logger.exception(
                        "chat_runtime_memory_tail_failed",
                        extra={"run_id": str(runtime_state.run_id), "chat_id": request.chat_id},
                    )
        except Exception as exc:  # Opening the detached session must not affect chat SSE.
            tail_error = tail_error or exc
            logger.exception(
                "chat_runtime_tail_session_failed",
                extra={"run_id": str(runtime_state.run_id), "chat_id": request.chat_id},
            )

        if tail_error is not None:
            try:
                await emitter.emit(
                    RuntimeEvent.status(
                        "post_final_tail_failed",
                        error=str(tail_error)[:500],
                        parent_entity_type="run",
                        parent_entity_id=str(runtime_state.run_id),
                    ),
                    phase=OrchestrationPhase.PIPELINE,
                )
            except Exception:
                logger.exception("chat_runtime_tail_failure_not_journaled", extra={"run_id": str(runtime_state.run_id)})

        try:
            await emitter.emit(
                RuntimeEvent.run_end(
                    run_id=str(runtime_state.run_id),
                    status=stop_reason.value,
                ),
                phase=OrchestrationPhase.PIPELINE,
            )
        except Exception:
            logger.exception("chat_runtime_tail_run_end_failed", extra={"run_id": str(runtime_state.run_id)})

    async def _finalize_memory(
        self,
        *,
        turn_mem: TurnMemory,
        runtime_state: RuntimeTurnState,
        request: PipelineRequest,
        stop_reason: PipelineStopReason,
        emitter: RuntimeEventLogger,
        budget_resolver: Optional[BudgetResolver] = None,
        logging_level: Optional[str] = None,
        session_factory: Any | None = None,
        start_event: asyncio.Event | None = None,
        terminal_orchestrator_id: str | None = None,
    ) -> AsyncGenerator[RuntimeEvent, None]:
        """Persist the turn's memory effects via MemoryWriter.

        Wraps every call in best-effort error handling: a write failure
        must never surface to the caller — the user already got their
        answer, we'd rather miss one turn of memory than double-fault.

        When RUNTIME_MEMORY_INLINE is False (default), the actual writeback
        is off-loaded to Celery for lower SSE latency.
        """
        # The chat root remains ``none`` by design.  If this turn executed an
        # observed agent, memory finalization is its asynchronous descendant.
        # Keep the chat root itself at ``none`` and disabled for raw streaming;
        # the memory orchestrator gets the inherited admission level instead.
        memory_orchestrator = _memory_orchestrator_id(str(runtime_state.run_id))
        observation_emitter = emitter.for_observation_level(
            runtime_state.descendant_logging_level,
        ).for_entity(
            entity_type="orchestrator",
            entity_id=memory_orchestrator,
            parent_entity_type="run",
            parent_entity_id=str(runtime_state.run_id),
        )
        # Convert runtime-owned logical task results to the memory writer's
        # bounded evidence DTO.
        task_projection = runtime_state.task_results
        turn_mem.agent_results = [
            AgentResultSnippet(
                agent=str(item.get("executor") or item.get("agent_slug") or item.get("agent") or ""),
                summary=str(item.get("description") or item.get("summary") or ""),
                success=item.get("outcome") in (None, "completed") and bool(item.get("success", True)),
                artifacts=list(item.get("artifacts") or (item.get("verified") or {}).get("artifacts") or []),
            )
            for item in task_projection
        ]
        turn_mem.artifacts = [
            item.model_dump(mode="json") for item in runtime_state.attachment_contexts
        ] + [
            artifact
            for item in task_projection
            for artifact in (item.get("artifacts") or (item.get("verified") or {}).get("artifacts") or [])
            if isinstance(artifact, dict)
        ]
        turn_mem.fact_run_ref = str(runtime_state.run_id)
        # Sync memory_bundle reference
        runtime_state.memory_bundle = turn_mem.memory_bundle
        assistant_final = runtime_state.final_answer or ""
        inline_memory = bool(RUNTIME_MEMORY_INLINE)
        if isinstance(request.sandbox_overrides, dict):
            inline_memory = inline_memory or bool(request.sandbox_overrides.get("memory_inline"))
        yield await observation_emitter.emit(
            RuntimeEvent.status(
                "memory_write_start",
                turn_number=turn_mem.turn_number,
                agent_results=len(turn_mem.agent_results or []),
                mode="inline" if inline_memory else "celery",
                entity_type="orchestrator",
                entity_id=memory_orchestrator,
                parent_entity_type="run",
                parent_entity_id=str(runtime_state.run_id),
            ),
            phase=OrchestrationPhase.PIPELINE,
        )
        if inline_memory:
            component_ids = {
                "fact_extractor": _memory_component_entity_id(str(runtime_state.run_id), "fact_extractor", 1),
                "fact_compactor": _memory_component_entity_id(str(runtime_state.run_id), "fact_compactor", 2),
            }
            yield await observation_emitter.emit(
                RuntimeEvent.orchestrator_start(
                    orchestrator_id=memory_orchestrator,
                    run_id=str(runtime_state.run_id),
                    role="memory",
                ),
                phase=OrchestrationPhase.PIPELINE,
            )
            for component, component_id in component_ids.items():
                yield await observation_emitter.emit(
                    RuntimeEvent.agent_start(
                        agent_execution_id=component_id,
                        parent_entity_type="orchestrator",
                        parent_entity_id=memory_orchestrator,
                        agent_slug=component,
                    ),
                    phase=OrchestrationPhase.PIPELINE,
                )
            memory_status = "completed"
            results: list[dict[str, Any]] = []
            failed_components: list[str] = []
            degraded_components: list[str] = []
            try:
                async def _memory_llm_event(event: RuntimeEvent) -> None:
                    await observation_emitter.emit(event, phase=OrchestrationPhase.PIPELINE)

                writer = self._assembler.build_memory_writer(
                    llm_event_sink=lambda _component, event: _memory_llm_event(event),
                    component_execution_ids=component_ids,
                )
                await writer.finalize(
                    memory=turn_mem,
                    user_message=request.request_text,
                    assistant_final=assistant_final,
                    terminal_reason=stop_reason,
                    sandbox_overrides=request.sandbox_overrides,
                )
                diagnostics = turn_mem.memory_diagnostics or {}
                write_status = diagnostics.get("memory_write_status", {})
                results = [item for item in (write_status.get("results") or []) if isinstance(item, dict)]
                failed_components = [str(item) for item in (write_status.get("failed_components") or [])]
                degraded_components = [str(item) for item in (write_status.get("degraded_components") or [])]
                for index, item in enumerate(results, start=1):
                    component_name = str(item.get("component_name") or "unknown")
                    component_entity_id = component_ids.get(
                        component_name,
                        _memory_component_entity_id(str(runtime_state.run_id), component_name, index),
                    )
                    component_status = str(item.get("status") or "completed")
                    for decision in item.get("decisions") or []:
                        if not isinstance(decision, dict):
                            continue
                        decision_payload = dict(decision)
                        decision_payload.pop("stage", None)
                        yield await observation_emitter.emit(
                            RuntimeEvent.status(
                                "memory_candidate_decision",
                                **decision_payload,
                                entity_type="agent_execution",
                                entity_id=component_entity_id,
                                parent_entity_type="orchestrator",
                                parent_entity_id=memory_orchestrator,
                            ),
                            phase=OrchestrationPhase.PIPELINE,
                        )
                    # Memory degradation/skipping is a completed best-effort
                    # post-response component, not a user-interaction pause.
                    lifecycle_status = "failed" if component_status == "failed" else "completed"
                    yield await observation_emitter.emit(
                        RuntimeEvent.status(
                            "memory_component_result",
                            component_name=component_name,
                            status=component_status,
                            inserted_count=item.get("inserted_count", 0),
                            updated_count=item.get("updated_count", 0),
                            skipped_count=item.get("skipped_count", 0),
                            error_code=item.get("error_code"),
                            error_message=item.get("error_message"),
                            duration_ms=item.get("duration_ms", 0),
                            facts=item.get("facts", []),
                            decision_counts=item.get("decision_counts", {}),
                            entity_type="agent_execution",
                            entity_id=component_entity_id,
                            parent_entity_type="orchestrator",
                            parent_entity_id=memory_orchestrator,
                        ),
                        phase=OrchestrationPhase.PIPELINE,
                    )
                    yield await observation_emitter.emit(
                        RuntimeEvent.agent_end(
                            agent_execution_id=component_entity_id,
                            parent_entity_type="orchestrator",
                            parent_entity_id=memory_orchestrator,
                            agent_slug=component_name,
                            status=lifecycle_status,
                        ),
                        phase=OrchestrationPhase.PIPELINE,
                    )
            except Exception as exc:  # noqa: BLE001
                memory_status = "failed"
                memory_writer_finalize_failures_total.labels(
                    stop_reason=stop_reason.value if stop_reason else "unknown"
                ).inc()
                yield await observation_emitter.emit(
                    RuntimeEvent.status(
                        "memory_write_failed",
                        error=str(exc)[:500],
                        turn_number=turn_mem.turn_number,
                        parent_entity_type="orchestrator",
                        parent_entity_id=memory_orchestrator,
                    ),
                    phase=OrchestrationPhase.PIPELINE,
                )
            yield await observation_emitter.emit(
                RuntimeEvent.status(
                    "memory_write_end",
                    turn_number=turn_mem.turn_number,
                    failed_components=failed_components,
                    degraded_components=degraded_components,
                    parent_entity_type="orchestrator",
                    parent_entity_id=memory_orchestrator,
                ),
                phase=OrchestrationPhase.PIPELINE,
            )
            yield await observation_emitter.emit(
                RuntimeEvent.orchestrator_end(
                    orchestrator_id=memory_orchestrator,
                    run_id=str(runtime_state.run_id),
                    status=memory_status,
                ),
                phase=OrchestrationPhase.PIPELINE,
            )
            return

        try:
            tail_id = str(uuid4())
            stream_key: Optional[str] = None
            if isinstance(request.sandbox_overrides, dict):
                raw_stream_key = request.sandbox_overrides.get("sandbox_run_id")
                if isinstance(raw_stream_key, str) and raw_stream_key.strip():
                    stream_key = raw_stream_key.strip()
            if not stream_key:
                stream_key = str(runtime_state.run_id)

            from app.workers.tasks_memory import (
                finalize_memory_task,
                MemoryFinalizePayload,
                FactPayload,
                SummaryPayload,
                AgentResultPayload,
                FactEvidencePayload,
            )
            memory_limits: Optional[dict[str, int]] = None
            facts_limits: Optional[dict[str, int]] = None
            conversation_limits: Optional[dict[str, int]] = None
            try:
                if budget_resolver is not None:
                    memory_entity_limits = await budget_resolver.resolve_orchestrator("memory", request.sandbox_overrides)
                    facts_entity_limits = await budget_resolver.resolve_orchestrator("facts", request.sandbox_overrides)
                    conversation_entity_limits = await budget_resolver.resolve_orchestrator(
                        "conversation",
                        request.sandbox_overrides,
                    )

                    def _limits_payload(entity_limits) -> Optional[dict[str, int]]:
                        payload = {
                            "iterations": getattr(entity_limits, "iterations", None),
                            "task_attempts": getattr(entity_limits, "task_attempts", None),
                            "agent_runs": getattr(entity_limits, "agent_runs", None),
                            "llm_calls": getattr(entity_limits, "llm_calls", None),
                            "tool_calls": getattr(entity_limits, "tool_calls", None),
                            "tokens_total": getattr(entity_limits, "tokens_total", None),
                            "retries": getattr(entity_limits, "retries", None),
                            "wall_time_ms": getattr(entity_limits, "wall_time_ms", None),
                        }
                        values = {k: int(v) for k, v in payload.items() if isinstance(v, int) and v > 0}
                        return values or None

                    memory_limits = _limits_payload(memory_entity_limits)
                    facts_limits = _limits_payload(facts_entity_limits)
                    conversation_limits = _limits_payload(conversation_entity_limits)
            except Exception:
                logger.debug("Unable to resolve memory component limits", exc_info=True)
            # explicit limits are optional; worker handles missing values.
            payload = MemoryFinalizePayload(
                chat_id=str(turn_mem.chat_id) if turn_mem.chat_id else None,
                user_id=str(turn_mem.user_id) if turn_mem.user_id else None,
                tenant_id=str(turn_mem.tenant_id) if turn_mem.tenant_id else None,
                turn_number=turn_mem.turn_number,
                user_message=request.request_text,
                assistant_final=assistant_final,
                summary=SummaryPayload(
                    chat_id=str(turn_mem.summary.chat_id),
                    goals=list(turn_mem.summary.goals or []),
                    done=list(turn_mem.summary.done or []),
                    entities=dict(turn_mem.summary.entities or {}),
                    open_questions=list(turn_mem.summary.open_questions or []),
                    raw_tail=turn_mem.summary.raw_tail or "",
                    last_updated_turn=turn_mem.summary.last_updated_turn,
                ),
                retrieved_facts=[
                    FactPayload(
                        scope=f.scope.value,
                        subject=f.subject,
                        value=f.value,
                        source=f.source.value if f.source else "USER_UTTERANCE",
                        tenant_id=str(f.tenant_id) if f.tenant_id else None,
                        confidence=f.confidence,
                    )
                    for f in (turn_mem.retrieved_facts or [])
                ],
                agent_results=[
                    AgentResultPayload(
                        agent=r.agent,
                        summary=r.summary,
                        success=r.success,
                    )
                    for r in turn_mem.agent_results
                ],
                fact_evidence=[FactEvidencePayload(**item.model_dump()) for item in turn_mem.fact_evidence],
                preflight_candidates=list(turn_mem.preflight_candidates or []),
                skip_llm_helpers=False,
                terminal_reason=stop_reason.value if stop_reason else None,
                sandbox_overrides=request.sandbox_overrides,
                runtime_run_id=str(runtime_state.run_id),
                chat_turn_id=request.chat_turn_id,
                tail_id=tail_id,
                stream_key=stream_key,
                memory_limits=memory_limits,
                facts_limits=facts_limits,
                conversation_limits=conversation_limits,
                logging_level=observation_emitter.context.level.value,
                runtime_log_context=(
                    observation_emitter.worker_payload()
                    if getattr(observation_emitter, "context", None) is not None
                    else None
                ),
            )
            from app.models.memory import MemoryFinalizeOutbox
            if session_factory is None:
                from app.core.db import get_session_factory
                session_factory = get_session_factory()
            outbox_payload = payload.model_dump(mode="json")
            async with session_factory() as outbox_session:
                existing = (await outbox_session.execute(
                    select(MemoryFinalizeOutbox).where(
                        MemoryFinalizeOutbox.runtime_run_id == str(runtime_state.run_id),
                    ).with_for_update()
                )).scalar_one_or_none()
                if existing is None:
                    outbox_uuid = uuid4()
                    outbox_row = MemoryFinalizeOutbox(
                        id=outbox_uuid,
                        runtime_run_id=str(runtime_state.run_id),
                        chat_turn_id=UUID(request.chat_turn_id) if request.chat_turn_id else None,
                        payload=outbox_payload,
                    )
                    outbox_session.add(outbox_row)
                    await outbox_session.commit()
                    outbox_id = str(outbox_uuid)
                else:
                    outbox_id = str(existing.id)
            # Intent is durable before waiting for assistant persistence. A
            # periodic dispatcher recovers it after API/broker failures.
            if start_event is not None:
                try:
                    await asyncio.wait_for(start_event.wait(), timeout=60)
                except TimeoutError:
                    logger.warning("chat_runtime_tail_persistence_wait_timed_out; outbox remains pending",
                                   extra={"run_id": str(runtime_state.run_id), "chat_id": request.chat_id})
                    return
            if terminal_orchestrator_id is not None:
                try:
                    await emitter.emit(RuntimeEvent.orchestrator_end(
                        orchestrator_id=terminal_orchestrator_id,
                        run_id=str(runtime_state.run_id), status="completed",
                    ), phase=OrchestrationPhase.PLANNER)
                except Exception:
                    logger.exception("chat_runtime_tail_orchestrator_end_failed",
                                     extra={"run_id": str(runtime_state.run_id)})
            async with session_factory() as outbox_session:
                outbox_row = await outbox_session.get(MemoryFinalizeOutbox, UUID(outbox_id))
                if outbox_row is not None and outbox_row.status != "completed":
                    outbox_row.status = "dispatched"
                    await outbox_session.commit()
            finalize_memory_task.apply_async(
                args=[{"outbox_id": outbox_id}],
                task_id=f"memory-finalize-{outbox_id}",
            )
            yield await observation_emitter.emit(
                RuntimeEvent.status(
                    "memory_write_dispatched",
                    turn_number=turn_mem.turn_number,
                    mode="celery",
                    tail_id=tail_id,
                    stream_key=stream_key,
                    runtime_run_id=str(runtime_state.run_id),
                    entity_type="orchestrator",
                    entity_id=_memory_orchestrator_id(str(runtime_state.run_id)),
                    parent_entity_type="run",
                    parent_entity_id=str(runtime_state.run_id),
                ),
                phase=OrchestrationPhase.PIPELINE,
            )
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to dispatch memory task to Celery: %s", exc)
            memory_writer_finalize_failures_total.labels(
                stop_reason=stop_reason.value if stop_reason else "unknown"
            ).inc()
            yield await observation_emitter.emit(
                RuntimeEvent.status(
                    "memory_write_failed",
                    error=str(exc)[:500],
                    turn_number=turn_mem.turn_number,
                    parent_entity_type="orchestrator",
                    parent_entity_id=_memory_orchestrator_id(str(runtime_state.run_id)),
                ),
                phase=OrchestrationPhase.PIPELINE,
            )
            return

    async def _resolve_available_agents_for_planner(
        self,
        *,
        platform,
        explicit_slug: Optional[str],
        user_id: UUID,
        tenant_id: UUID,
    ) -> tuple[List[dict], dict]:
        """Build planner-visible agents with RBAC and explicit-slug validation.

        Why:
        - Platform snapshot provides routable agents globally.
        - Real availability is user/tenant-specific (RBAC + published version existence).
        - Without this filter planner can select an agent that preflight will reject.
        """
        candidates = platform.available_agents_for_planner(explicit_slug)

        # Validate explicit slug: keep pinning behavior, but only if there is
        # a published version for this tenant context.
        if explicit_slug:
            from app.models.agent import AgentLaunchMode, agent_launch_modes
            from app.core.exceptions import AgentUnavailableError
            selected_agent = await AgentService(self._session).get_agent_by_slug(explicit_slug)
            if AgentLaunchMode.RUNTIME not in agent_launch_modes(selected_agent):
                raise AgentUnavailableError(
                    "This agent does not allow runtime invocation",
                    reason_code="agent_launch_mode_disabled",
                )
            try:
                await AgentService(self._session).resolve_published_version(
                    agent_slug=explicit_slug,
                    tenant_id=tenant_id,
                )
            except Exception:
                logger.warning(
                    "Explicit agent slug '%s' is not runtime-resolvable",
                    explicit_slug,
                )
                from app.core.exceptions import AgentUnavailableError
                raise AgentUnavailableError(
                    f"Agent '{explicit_slug}' is not available or has no published version",
                    reason_code="agent_not_found",
                )

        default_collection_allow = bool(
            (platform.config or {}).get("default_collection_allow", True),
        )
        rbac = RuntimeRbacResolver(PermissionService(self._session))
        effective = await rbac.resolve_effective_permissions(
            user_id=user_id,
            tenant_id=tenant_id,
            default_collection_allow=default_collection_allow,
        )
        filtered, denied = rbac.filter_agents_by_slug(
            candidates,
            effective_permissions=effective,
            slug_getter=lambda item: str((item or {}).get("slug") or "").strip() or None,
            default_allow=False,
        )
        candidate_slugs = sorted({
            str((item or {}).get("slug") or "").strip()
            for item in candidates
            if str((item or {}).get("slug") or "").strip()
        })
        candidate_agent_details = {
            slug: {
                "label": str((item or {}).get("name") or slug)[:255],
                "description": str((item or {}).get("description") or "").strip()[:600] or None,
            }
            for item in candidates
            if (slug := str((item or {}).get("slug") or "").strip())
        }
        allowed_slugs = sorted({
            str((item or {}).get("slug") or "").strip()
            for item in filtered
            if str((item or {}).get("slug") or "").strip()
        })
        denied_slugs = sorted(set(denied))
        audit_payload = {
            "default_collection_allow": effective.default_collection_allow,
            "candidates": candidate_slugs,
            "candidate_agent_details": candidate_agent_details,
            "allowed": allowed_slugs,
            "denied_by_rbac": denied_slugs,
            "before_count": len(candidates),
            "after_count": len(filtered),
        }
        logger.info("Runtime RBAC planner agent filter: %s", audit_payload)
        return filtered, audit_payload
