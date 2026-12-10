"""
ExecutionPreflight — фасад для подготовки ExecutionRequest.

Координирует:
- AgentResolver (загрузка агента + версии + available_actions)
- OperationRouter (permissions + data instances + operations + execution targets)
- Определение execution mode (FULL / PARTIAL / UNAVAILABLE)
- Сборку ExecutionRequest
- Логирование routing decision

НЕ делает:
- Не выбирает агента (agent_slug уже определён triage/pipeline)
- Не планирует шаги
- Не вызывает LLM
"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.agent_resolver import AgentResolver
from app.agents.contracts import (
    AvailableActions,
    MissingRequirements,
    ResolvedDataInstance,
    ResolvedOperation,
)
from app.agents.operation_router import OperationRouter, OperationResolveResult
from app.agents.preflight_policy import apply_operation_policy_filter
from app.agents.runtime_rbac_resolver import RuntimeRbacResolver
from app.agents.runtime_graph import RuntimeExecutionGraph
from app.core.exceptions import AgentUnavailableError, AppError as PreflightError
from app.core.logging import get_logger
from app.models.agent import Agent, AgentLaunchMode, agent_launch_modes
from app.services.permission_service import EffectivePermissions, PermissionService
from app.services.sandbox_override_resolver import SandboxToolOverrides
from app.runtime.events import OrchestrationPhase, RuntimeEvent, RuntimeEventType

logger = get_logger(__name__)


class ExecutionMode(str, Enum):
    """Режим выполнения агента."""
    FULL = "full"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"


class RoutingStatus(str, Enum):
    """Статус routing decision."""
    SUCCESS = "success"
    FAILED = "failed"
    UNAVAILABLE = "unavailable"


def _build_access_items(*, operations: List[Any], missing: Any,
                        configured_operations: List[Dict[str, Any]],
                        denied_source_keys: set[str]) -> List[dict]:
    """Project preflight's effective tools without leaking raw routing diagnostics."""
    items: Dict[str, dict] = {}
    for operation in operations:
        tool_key = str(getattr(operation, "operation_slug", "")).strip()
        if not tool_key:
            continue
        items[tool_key] = {"kind": "tool", "key": tool_key,
                "label": str(getattr(operation, "name", None) or tool_key),
                "status": "available", "risk_level": str(getattr(operation, "risk_level", "unknown")),
                **({"description": str(operation.discovery_description).strip()[:600]}
                   if getattr(operation, "discovery_description", None) else {}),
                "source_label": ("Система" if getattr(operation, "scope", None) == "system" else
                    str(getattr(operation, "provider_instance_slug", None) or getattr(operation, "data_instance_slug", "")))}
    for operation in configured_operations:
        key = str(operation.get("key") or "").strip()
        if not key:
            continue
        source_key = str(operation.get("source_key") or "").strip()
        reason_code = "blocked_by_rbac" if source_key in denied_source_keys else "tool_unavailable"
        reason = "Недоступен по правам доступа" if reason_code == "blocked_by_rbac" else "Не прошёл проверку доступности"
        items.setdefault(key, {"kind": "tool", "key": key, "label": str(operation.get("label") or key),
            "status": "unavailable", "reason_code": reason_code, "reason": reason,
            **({"description": str(operation["description"]).strip()[:600]} if operation.get("description") else {}),
            "source_label": str(operation.get("source_label") or "Система"),
            **({"risk_level": operation["risk_level"]} if operation.get("risk_level") else {})})
    for tool_key in getattr(missing, "tools", []) or []:
        key = str(tool_key)
        items.setdefault(key, {"kind": "tool", "key": key, "label": key,
            "status": "unavailable", "reason_code": "tool_unavailable", "reason": "Инструмент недоступен"})
    return list(items.values())


@dataclass
class ExecutionRequest:
    """Запрос на выполнение агента."""
    run_id: UUID
    agent_slug: str
    agent: Agent
    user_id: UUID
    tenant_id: UUID

    # v2: prompt from AgentVersion
    prompt: str = ""
    agent_version: Optional["AgentVersion"] = None

    # v2: resolved policy/limit data from AgentVersion → PolicyVersion/LimitVersion
    policy_data: Dict[str, Any] = field(default_factory=dict)
    limit_data: Dict[str, Any] = field(default_factory=dict)

    intent: Optional[str] = None
    intent_confidence: float = 0.0

    available_actions: Optional[AvailableActions] = None
    resolved_data_instances: List[ResolvedDataInstance] = field(default_factory=list)
    resolved_operations: List[ResolvedOperation] = field(default_factory=list)
    execution_graph: RuntimeExecutionGraph = field(default_factory=RuntimeExecutionGraph)

    effective_permissions: Optional[EffectivePermissions] = None

    mode: ExecutionMode = ExecutionMode.FULL

    missing_requirements: Optional[MissingRequirements] = None
    partial_mode_warning: Optional[str] = None

    routing_reasons: List[str] = field(default_factory=list)
    routed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    routing_duration_ms: int = 0
    request_text: Optional[str] = None
    sandbox_session_id: Optional[UUID] = None
    sandbox_branch_id: Optional[UUID] = None
    sandbox_snapshot_id: Optional[UUID] = None
    sandbox_trace: Dict[str, Any] = field(default_factory=dict)
    rbac_audit: Dict[str, Any] = field(default_factory=dict)


class ExecutionPreflight:
    """Фасад: собирает ExecutionRequest из AgentResolver + OperationRouter.

    Пример использования:
        preflight = ExecutionPreflight(session)
        exec_request = await preflight.prepare(
            agent_slug="chat-rag",
            user_id=user_id,
            tenant_id=tenant_id,
            request_text="Найди документацию по API",
        )
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.agent_resolver = AgentResolver(session)
        self.operation_router = OperationRouter(session)
        self.runtime_rbac_resolver = RuntimeRbacResolver(PermissionService(session))

    async def prepare(
        self,
        agent_slug: str,
        user_id: UUID,
        tenant_id: UUID,
        request_text: Optional[str] = None,
        allow_partial: bool = False,
        agent_version_id: Optional[UUID] = None,
        platform_config: Optional[Dict[str, Any]] = None,
        include_routable_agents: bool = True,
        routable_agents_override: Optional[List[Any]] = None,
        effective_permissions_override: Optional[EffectivePermissions] = None,
        sandbox_tool_overrides: Optional[SandboxToolOverrides] = None,
        run_credential_overrides: Optional[Dict[str, Any]] = None,
        event_sink: Optional[Any] = None,
        trace_parent_id: Optional[str] = None,
        enable_operations: bool = True,
        launch_mode: AgentLaunchMode | None = None,
    ) -> ExecutionRequest:
        """Prepare ExecutionRequest for an already selected agent.

        Args:
            agent_slug: Slug агента (уже выбран triage/pipeline).
            user_id: User UUID.
            tenant_id: Tenant UUID.
            request_text: Текст запроса (для логирования).
            allow_partial: Разрешить partial execution.
            agent_version_id: Закреплённая версия для возобновления или явного запуска.
            enable_operations: False skips all collection/system operation discovery.

        Returns:
            ExecutionRequest, готовый к передаче в runtime.

        Raises:
            AgentUnavailableError: Если required operations/collections недоступны.
            PreflightError: Если preflight не удался.
        """
        start_time = time.time()
        run_id = uuid.uuid4()
        routing_reasons: List[str] = []

        if run_credential_overrides:
            # Run-scoped A2A credential overrides: applied to the operation
            # router so matching data instances resolve the transient
            # credentials instead of the stored cascade.
            self.operation_router.apply_run_credential_overrides(run_credential_overrides)

        async def emit(event_type: RuntimeEventType, **payload: Any) -> None:
            if event_sink is None:
                return
            await event_sink.emit(
                RuntimeEvent(event_type, {
                    "entity_type": "preflight",
                    "entity_id": str(run_id),
                    "parent_entity_type": "agent_execution" if trace_parent_id else "run",
                    "parent_entity_id": trace_parent_id,
                    "agent_slug": agent_slug,
                    **payload,
                }),
                phase=OrchestrationPhase.AGENT,
            )

        async def emit_rbac(rbac_audit: Dict[str, Any]) -> None:
            if event_sink is None or trace_parent_id is None:
                return
            await event_sink.emit(
                RuntimeEvent(RuntimeEventType.RBAC_SNAPSHOT, {
                    "entity_type": "agent_execution",
                    "entity_id": trace_parent_id,
                    "rbac": rbac_audit,
                }),
                phase=OrchestrationPhase.AGENT,
            )

        await emit(RuntimeEventType.PREFLIGHT_STARTED)

        try:
            # 1. Resolve agent + version
            logger.debug(
                "preflight_stage_started",
                extra={"agent_slug": agent_slug, "stage": "agent_resolution"},
            )
            agent_result = await self.agent_resolver.resolve(
                agent_slug=agent_slug,
                tenant_id=tenant_id,
                agent_version_id=agent_version_id,
                include_routable_agents=include_routable_agents,
            )
            agent_slug = agent_result.agent.slug
            if launch_mode is not None and launch_mode not in agent_launch_modes(agent_result.agent):
                raise AgentUnavailableError(
                    f"This agent does not allow {launch_mode.value} invocation",
                    reason_code="agent_launch_mode_disabled",
                )
            logger.debug(
                "preflight_stage_completed",
                extra={"agent_slug": agent_slug, "stage": "agent_resolution", "duration_ms": int((time.time() - start_time) * 1000)},
            )
            routing_reasons.append(f"Agent '{agent_slug}' loaded")

            # 2. Resolve instances + operations + permissions
            default_collection_allow = bool(
                (platform_config or {}).get("default_collection_allow", True)
            )
            effective_permissions = effective_permissions_override
            if effective_permissions is None:
                effective_permissions = await self.runtime_rbac_resolver.resolve_effective_permissions(
                    user_id=user_id,
                    tenant_id=tenant_id,
                    default_collection_allow=default_collection_allow,
                )
            agent_allowed = self.runtime_rbac_resolver.is_agent_allowed(
                effective_permissions=effective_permissions,
                agent_slug=agent_slug,
                default_allow=False,
            )
            rbac_audit: Dict[str, Any] = {
                "agent_slug": agent_slug,
                "agent_access": {
                    "slug": agent_slug,
                    "allowed": agent_allowed,
                    "reason": "Разрешён runtime RBAC" if agent_allowed else "Запрещён runtime RBAC",
                },
            }
            await emit_rbac(rbac_audit)
            if not agent_allowed:
                raise AgentUnavailableError(
                    f"Access denied for agent '{agent_slug}' by RBAC policy",
                    missing=MissingRequirements(),
                    reason_code="rbac_agent_invoke_denied",
                    details={"agent_slug": agent_slug},
                )
            operations_started = time.time()
            logger.debug(
                "preflight_stage_started",
                extra={"agent_slug": agent_slug, "stage": "operation_resolution"},
            )
            operation_result = OperationResolveResult(effective_permissions=effective_permissions)
            if enable_operations:
                operation_result = await self._resolve_operations(
                    user_id=user_id,
                    tenant_id=tenant_id,
                    agent_slug=agent_slug,
                    agent=agent_result.agent,
                    effective_permissions_override=effective_permissions,
                    default_collection_allow=default_collection_allow,
                    sandbox_tool_overrides=sandbox_tool_overrides,
                )
            logger.debug(
                "preflight_stage_completed",
                extra={
                    "agent_slug": agent_slug,
                    "stage": "operation_resolution",
                    "duration_ms": int((time.time() - operations_started) * 1000),
                    "operations_count": len(operation_result.resolved_operations),
                    "data_instances_count": len(operation_result.resolved_data_instances),
                },
            )
            routing_reasons.append(
                f"Permissions resolved: "
                f"{len(operation_result.resolved_operations)} operations, "
                f"{len(operation_result.resolved_data_instances)} data instances"
            )

            # 2b. Apply unified collection access filter.
            collection_filter_reason, collection_filter_audit = self._apply_collection_filter(
                operation_result=operation_result,
                agent=agent_result.agent,
                agent_slug=agent_slug,
                default_collection_allow=default_collection_allow,
            )
            if collection_filter_reason:
                routing_reasons.append(collection_filter_reason)
            rbac_audit["collection_filter"] = collection_filter_audit
            await emit_rbac(rbac_audit)

            # 2c. Apply platform operation policy filter before planner snapshot.
            filtered_out = apply_operation_policy_filter(
                operation_result=operation_result,
                platform_config=platform_config or {},
            )
            if filtered_out:
                operation_result.missing.tools.extend(sorted(filtered_out))
                routing_reasons.append(
                    f"Platform policy filtered operations: {', '.join(sorted(filtered_out))}"
                )

            # 3. Build available_actions from resolved operations
            actions_started = time.time()
            logger.debug(
                "preflight_stage_started",
                extra={"agent_slug": agent_slug, "stage": "available_actions"},
            )
            agent_result_with_actions, agent_reasons = await self._build_available_actions(
                agent_result=agent_result,
                operation_result=operation_result,
                include_routable_agents=include_routable_agents,
                routable_agents_override=routable_agents_override,
            )
            logger.debug(
                "preflight_stage_completed",
                extra={"agent_slug": agent_slug, "stage": "available_actions", "duration_ms": int((time.time() - actions_started) * 1000)},
            )
            routing_reasons.extend(agent_reasons)

            # 4. Determine execution mode
            mode = self._determine_execution_mode(
                missing=operation_result.missing,
                available_operations_count=len(operation_result.resolved_operations),
                allow_partial=allow_partial,
            )

            if mode == ExecutionMode.UNAVAILABLE:
                routing_reasons.append(f"Execution unavailable: {operation_result.missing.to_message()}")
                await self._log_decision(
                    run_id=run_id, user_id=user_id, tenant_id=tenant_id,
                    request_text=request_text, agent_slug=agent_slug,
                    mode=mode, missing=operation_result.missing,
                    available_operations=operation_result.resolved_operations,
                    available_collections=[item.slug for item in operation_result.resolved_data_instances],
                    execution_graph=operation_result.execution_graph,
                    routing_reasons=routing_reasons,
                    status=RoutingStatus.UNAVAILABLE,
                    duration_ms=int((time.time() - start_time) * 1000),
                )
                raise AgentUnavailableError(
                    f"Agent '{agent_slug}' cannot be executed: {operation_result.missing.to_message()}",
                    missing=operation_result.missing,
                )

            routing_reasons.append(f"Execution mode: {mode.value}")

            # 5. Generate partial mode warning
            partial_warning = self._build_partial_warning(operation_result.missing, mode)
            if partial_warning:
                routing_reasons.append(f"Partial mode warning: {partial_warning}")

            # 6. Build ExecutionRequest
            exec_request = ExecutionRequest(
                run_id=run_id,
                agent_slug=agent_slug,
                agent=agent_result.agent,
                agent_version=agent_result.agent_version,
                user_id=user_id,
                tenant_id=tenant_id,
                prompt=agent_result.agent_version.compiled_prompt if agent_result.agent_version else "",
                available_actions=agent_result_with_actions,
                resolved_data_instances=operation_result.resolved_data_instances,
                resolved_operations=operation_result.resolved_operations,
                execution_graph=operation_result.execution_graph,
                effective_permissions=operation_result.effective_permissions,
                mode=mode,
                missing_requirements=operation_result.missing if operation_result.missing.has_missing else None,
                partial_mode_warning=partial_warning,
                routing_reasons=routing_reasons,
                routing_duration_ms=int((time.time() - start_time) * 1000),
                request_text=request_text[:500] if request_text else None,
                rbac_audit=rbac_audit,
            )

            await self._log_decision(
                run_id=run_id, user_id=user_id, tenant_id=tenant_id,
                request_text=request_text, agent_slug=agent_slug,
                mode=mode, missing=operation_result.missing,
                available_operations=operation_result.resolved_operations,
                available_collections=[item.slug for item in operation_result.resolved_data_instances],
                execution_graph=operation_result.execution_graph,
                routing_reasons=routing_reasons,
                status=RoutingStatus.SUCCESS,
                duration_ms=exec_request.routing_duration_ms,
            )
            await emit(
                RuntimeEventType.PREFLIGHT_COMPLETED,
                mode=mode.value,
                duration_ms=exec_request.routing_duration_ms,
                operations_count=len(operation_result.resolved_operations),
                data_instances_count=len(operation_result.resolved_data_instances),
                missing={
                    "tools": list(operation_result.missing.tools),
                    "collections": list(operation_result.missing.collections),
                    "credentials": list(operation_result.missing.credentials),
                },
                rbac_audit=exec_request.rbac_audit,
            )
            await emit(
                RuntimeEventType.PREFLIGHT_SNAPSHOT,
                mode=mode.value,
                limits=exec_request.limit_data,
                rbac_audit=exec_request.rbac_audit,
            )
            access_items = _build_access_items(
                operations=exec_request.resolved_operations, missing=operation_result.missing,
                configured_operations=exec_request.rbac_audit.get("configured_operations", []),
                denied_source_keys=set(exec_request.rbac_audit.get("denied_by_rbac", [])) |
                    set(exec_request.rbac_audit.get("denied_by_capability", [])),
            )
            await emit(
                RuntimeEventType.ACCESS_SNAPSHOT,
                entity_type="preflight",
                entity_id=trace_parent_id or str(run_id),
                parent_entity_type="agent_execution" if trace_parent_id else "orchestrator",
                parent_entity_id=trace_parent_id or str(run_id),
                items=access_items,
            )

            return exec_request

        except asyncio.CancelledError:
            logger.warning(
                "preflight_cancelled",
                extra={"agent_slug": agent_slug, "duration_ms": int((time.time() - start_time) * 1000)},
            )
            await emit(
                RuntimeEventType.PREFLIGHT_FAILED,
                reason="cancelled",
                duration_ms=int((time.time() - start_time) * 1000),
            )
            raise
        except AgentUnavailableError:
            await emit(RuntimeEventType.PREFLIGHT_FAILED, reason="unavailable")
            raise
        except Exception as e:
            logger.error(f"Preflight failed: {e}", exc_info=True)
            await self._log_decision(
                run_id=run_id, user_id=user_id, tenant_id=tenant_id,
                request_text=request_text, agent_slug=agent_slug,
                mode=ExecutionMode.UNAVAILABLE,
                missing=MissingRequirements(),
                available_operations=[],
                available_collections=[],
                execution_graph=RuntimeExecutionGraph(),
                routing_reasons=routing_reasons + [f"Error: {str(e)}"],
                status=RoutingStatus.FAILED,
                duration_ms=int((time.time() - start_time) * 1000),
                error_message=str(e),
            )
            await emit(
                RuntimeEventType.PREFLIGHT_FAILED,
                reason="exception",
                duration_ms=int((time.time() - start_time) * 1000),
                error_code=type(e).__name__,
            )
            raise PreflightError(f"Preflight failed: {e}") from e

    async def _resolve_operations(
        self,
        *,
        user_id: UUID,
        tenant_id: UUID,
        agent_slug: str,
        agent: Any,
        effective_permissions_override: Optional[EffectivePermissions],
        default_collection_allow: bool,
        sandbox_tool_overrides: Optional[SandboxToolOverrides],
    ) -> Any:
        """Step 2: resolve data instances and operations with checked permissions."""
        collection_ids: Optional[set[str]] = None
        if not bool(getattr(agent, "allow_all_collections", False)):
            collection_ids = {
                str(collection_id)
                for collection_id in (getattr(agent, "allowed_collection_ids", None) or [])
            }
        operation_result = await self.operation_router.resolve(
            user_id=user_id,
            tenant_id=tenant_id,
            effective_permissions=effective_permissions_override,
            default_collection_allow=default_collection_allow,
            collection_ids=collection_ids,
            sandbox_tool_overrides=sandbox_tool_overrides,
        )
        return operation_result

    def _apply_collection_filter(
        self,
        *,
        operation_result: Any,
        agent: Any,
        agent_slug: str,
        default_collection_allow: bool,
    ) -> tuple[Optional[str], Dict[str, Any]]:
        """Step 2b: filter data instances/operations by agent capability + RBAC. Returns a log reason or None."""
        allow_all_collections = bool(getattr(agent, "allow_all_collections", False)) if agent else False
        capability_ids: Optional[set] = None if allow_all_collections else set()
        if (
            not allow_all_collections
            and agent
            and getattr(agent, "allowed_collection_ids", None)
        ):
            capability_ids = {str(cid) for cid in agent.allowed_collection_ids}

        permissions = operation_result.effective_permissions
        default_collection_allow = getattr(permissions, "default_collection_allow", default_collection_allow)
        before_instances = list(operation_result.resolved_data_instances or [])
        by_capability_denied: list[str] = []
        by_rbac_denied: list[str] = []
        allowed_after_filter: list[str] = []

        def _passes(collection_id: Any, collection_slug: Optional[str]) -> bool:
            cid_str = str(collection_id) if collection_id else ""
            if capability_ids is not None and cid_str not in capability_ids:
                by_capability_denied.append(collection_slug or cid_str or "unknown")
                return False
            if collection_slug and permissions is not None:
                if not permissions.is_collection_allowed(collection_slug):
                    by_rbac_denied.append(collection_slug)
                    return False
            return True

        before_count = len(before_instances)
        filtered_instances = [
            inst for inst in before_instances
            if _passes(inst.collection_id, inst.collection_slug)
        ]
        allowed_after_filter = sorted({
            str(inst.collection_slug or inst.slug or "").strip()
            for inst in filtered_instances
            if str(inst.collection_slug or inst.slug or "").strip()
        })
        all_candidates = sorted({
            str(inst.collection_slug or inst.slug or "").strip()
            for inst in before_instances
            if str(inst.collection_slug or inst.slug or "").strip()
        })
        candidate_source_details = {
            key: {
                "label": str(getattr(inst, "name", None) or key)[:255],
                "description": str(getattr(inst, "description", None) or getattr(inst, "data_description", None) or
                    getattr(inst, "usage_purpose", None) or "").strip()[:600] or None,
            }
            for inst in before_instances
            if (key := str(inst.collection_slug or inst.slug or "").strip())
        }
        bound_collections = sorted({
            str(inst.collection_slug or "").strip()
            for inst in before_instances
            if capability_ids is not None and str(inst.collection_id or "") in capability_ids and str(inst.collection_slug or "").strip()
        })
        audit_payload = {
            "agent_slug": agent_slug,
            "default_collection_allow": bool(default_collection_allow),
            "allow_all_collections": allow_all_collections,
            "capability_bound_collection_ids": sorted(capability_ids) if capability_ids is not None else [],
            "capability_bound_collections": bound_collections,
            "candidates": all_candidates,
            "candidate_source_details": candidate_source_details,
            "allowed": allowed_after_filter,
            "denied_by_capability": sorted(set(by_capability_denied)),
            "denied_by_rbac": sorted(set(by_rbac_denied)),
            "configured_operations": [
                {"key": str(op.operation_slug), "label": str(op.name or op.operation_slug),
                 "source_key": str(op.collection_slug or op.data_instance_slug or ""),
                 "scope": str(op.scope),
                 "description": str(op.discovery_description or "").strip()[:600] or None,
                 "source_label": ("Система" if op.scope == "system" else
                     str(op.provider_instance_slug or op.data_instance_slug or "")),
                 "risk_level": str(op.risk_level)}
                for op in operation_result.resolved_operations
            ],
            "before_count": before_count,
            "after_count": len(filtered_instances),
        }
        logger.debug("Runtime RBAC agent collection filter: %s", audit_payload)

        operation_result.resolved_data_instances = filtered_instances
        allowed_instance_slugs = {inst.slug for inst in filtered_instances}
        allowed_collection_slugs = {inst.collection_slug for inst in filtered_instances if inst.collection_slug}
        before_operations = list(operation_result.resolved_operations or [])
        allowed_op_slugs = {
            op.operation_slug
            for op in operation_result.resolved_operations
            if (
                op.scope == "system"
                or (op.collection_slug in allowed_collection_slugs if op.collection_slug
                    else op.data_instance_slug in allowed_instance_slugs)
            )
        }
        operation_result.resolved_operations = [
            op for op in operation_result.resolved_operations
            if op.operation_slug in allowed_op_slugs
        ]
        operation_result.execution_graph.filter_by_operation_slugs(allowed_op_slugs)
        if len(filtered_instances) == before_count and len(operation_result.resolved_operations) == len(before_operations):
            return None, audit_payload
        return (
            f"Collection access filter: {before_count} → {len(filtered_instances)} instances "
            f"(capability={'set' if capability_ids is not None else 'any'}, "
            f"rbac_default_allow={default_collection_allow})"
        ), audit_payload

    async def _build_available_actions(
        self,
        *,
        agent_result: Any,
        operation_result: Any,
        include_routable_agents: bool,
        routable_agents_override: Optional[List[Any]],
    ) -> tuple:
        """Step 3: build AvailableActions with RBAC-filtered routable agents. Returns (actions, reasons)."""
        reasons: List[str] = []
        if include_routable_agents:
            if routable_agents_override is not None:
                routable_agents = list(routable_agents_override)
                reasons.append(f"Routable agents source: snapshot ({len(routable_agents)})")
            else:
                routable_agents = await self.agent_resolver.agent_service.list_routable_agents()
        else:
            routable_agents = []

        if routable_agents:
            routable_agents, denied_slugs = self.runtime_rbac_resolver.filter_agents_by_slug(
                routable_agents,
                effective_permissions=operation_result.effective_permissions,
                slug_getter=lambda item: getattr(item, "slug", None),
                default_allow=False,
            )
            if denied_slugs:
                reasons.append("RBAC filtered routable agents: " + ", ".join(sorted(denied_slugs)))

        actions = await self.agent_resolver.available_actions_builder.build(
            agent=agent_result.agent,
            agent_version=agent_result.agent_version,
            resolved_operations=operation_result.resolved_operations,
            routable_agents=routable_agents,
        )
        return actions, reasons

    @staticmethod
    def _determine_execution_mode(
        missing: MissingRequirements,
        available_operations_count: int,
        allow_partial: bool,
    ) -> ExecutionMode:
        """Determine execution mode based on missing requirements."""
        if not missing.has_missing:
            return ExecutionMode.FULL
        if available_operations_count > 0:
            return ExecutionMode.PARTIAL if allow_partial else ExecutionMode.UNAVAILABLE
        return ExecutionMode.UNAVAILABLE

    @staticmethod
    def _build_partial_warning(
        missing: MissingRequirements,
        mode: ExecutionMode,
    ) -> Optional[str]:
        """Generate partial mode warning if applicable."""
        if mode != ExecutionMode.PARTIAL or not missing.has_missing:
            return None
        warning_parts = []
        if missing.tools:
            warning_parts.append(f"tools: {', '.join(missing.tools)}")
        if missing.collections:
            warning_parts.append(f"collections: {', '.join(missing.collections)}")
        if missing.credentials:
            warning_parts.append(f"credentials for: {', '.join(missing.credentials)}")
        return (
            "Running in partial mode. Some capabilities are unavailable:\n"
            f"{'; '.join(warning_parts)}.\n"
            "Responses may be incomplete or less accurate."
        )

    async def _log_decision(self, **decision: Any) -> None:
        """Record a redacted routing decision without making preflight stateful.

        Runtime lifecycle events are emitted by the canonical pipeline logger;
        this structured application log is only the preflight diagnostic and
        must never be allowed to break execution.
        """
        safe = {
            "run_id": str(decision.get("run_id") or ""),
            "agent_slug": str(decision.get("agent_slug") or ""),
            "status": getattr(decision.get("status"), "value", decision.get("status")),
            "mode": getattr(decision.get("mode"), "value", decision.get("mode")),
            "duration_ms": decision.get("duration_ms"),
            "routing_reasons": list(decision.get("routing_reasons") or [])[:40],
        }
        if decision.get("error_message"):
            safe["error"] = str(decision["error_message"])
        logger.debug("runtime_preflight_decision", extra={"decision": safe})
