"""Adapt one authenticated API invocation to the canonical agent executor."""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.context import RuntimeDependencies, ToolContext
from app.core.db import get_session_factory
from app.core.exceptions import ConflictError, ExternalServiceError, ForbiddenError, ValidationError
from app.core.http.clients import LLMClientProtocol
from app.models.agent import Agent, AgentLaunchMode, AgentType, agent_launch_modes
from app.models.agent_version import AgentVersion, AgentVersionStatus
from app.runtime.agent_executor import AgentExecutor
from app.runtime.events import OrchestrationPhase, RuntimeEvent
from app.runtime.interaction import InteractionRequired
from app.runtime.a2a_confirmation import CONFIRMATION_ERRORS, CONFIRMATION_NOT_ALLOWED, INPUT_REQUIRED
from app.runtime.orchestrator_contracts import (
    FreshnessPolicy, ResponseSpec, TaskConfirmationRequired, TaskExecutionError, TaskRequest,
)
from app.runtime.turn_state import RuntimeTurnState
from app.schemas.shadow_agents import ShadowAgentRequest, ShadowAgentResponse
from app.services.agent_service import AgentService
from app.services.memory_scope_preferences_service import MemoryScopePreferencesService
from app.services.run_credential_service import RunCredentialService
from app.core import credential_trace
from app.services.durable_runtime_service import DurableRuntimeClaim
from app.services.shadow_execution_guard_service import ShadowExecutionGuardService
from app.services.runtime_execution_guard_service import RuntimeExecutionGuardError
from app.runtime.memory.execution_context import memory_execution_context
from app.runtime.memory.effective_scope import EffectiveScopeContext
from app.services.permission_service import PermissionService
from app.services.runtime_config_service import RuntimeConfigService
from app.services.runtime_event_logger import (
    RuntimeEventLogger,
    RuntimeEventJournalFactory, RuntimeLogContext, RuntimeLoggingLevel,
)


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DirectA2AExecution:
    claim: DurableRuntimeClaim
    chat_id: UUID
    checkpoint: dict = field(default_factory=dict)
    answers: list[dict] = field(default_factory=list)
    confirmation_tokens: list[str] = field(default_factory=list)
    confirmed_task_id: str | None = None


class ShadowAgentService:
    def __init__(self, session: AsyncSession, llm_client: LLMClientProtocol) -> None:
        self.session = session
        self.executor = AgentExecutor(session=session, llm_client=llm_client)

    async def validate(
        self, request: ShadowAgentRequest, *, user_id: UUID, tenant_id: UUID, a2a: bool = False,
    ) -> tuple[Agent, AgentVersion]:
        agents = AgentService(self.session)
        agent = await agents.get_agent_by_slug(request.agent)
        permissions = await PermissionService(self.session).resolve_permissions(
            user_id=user_id, tenant_id=tenant_id,
        )
        if not permissions.is_agent_allowed(agent.slug):
            raise ForbiddenError("Access denied for agent invocation")
        if not a2a and agent.agent_type != AgentType.SHADOW.value:
            raise ConflictError("This endpoint accepts only shadow agents")
        if AgentLaunchMode.A2A not in agent_launch_modes(agent) or getattr(agent, "lifecycle_status", None) == "deprecated":
            raise ForbiddenError("This agent does not allow direct invocation")
        version = await agents.resolve_published_version(agent.slug, tenant_id=tenant_id)
        if version.status != AgentVersionStatus.PUBLISHED.value:
            raise ConflictError("Shadow invocation requires a published agent version")
        return agent, version

    async def invoke(
        self, request: ShadowAgentRequest, *, user_id: UUID, tenant_id: UUID,
        scopes: list[str], request_id: str,
        invocation_id: UUID | None = None, claim_id: UUID | None = None,
        a2a: bool = False, a2a_context: dict | None = None, a2a_key: str | None = None,
        direct: DirectA2AExecution | None = None,
    ) -> ShadowAgentResponse:
        launch = {"a2a": True} if a2a else {}
        agent, version = await self.validate(request, user_id=user_id, tenant_id=tenant_id, **launch)
        scope_context = await self.resolve_scope_context(request, user_id=user_id, tenant_id=tenant_id)
        platform_config = await RuntimeConfigService(self.session).get_pipeline_config()
        # The journal run doubles as the durable invocation identity: admin
        # traces and the external-request read model join on it directly.
        run_id = direct.claim.run_id if direct is not None else invocation_id or uuid4()
        execution_id = uuid4()
        launch_identity = self._launch_identity(a2a, a2a_context)
        level = RuntimeLoggingLevel.parse(agent.logging_level)
        session_factory = get_session_factory()
        journal = RuntimeEventJournalFactory.create(
            context=RuntimeLogContext(
                run_id=run_id, level=level, origin="shadow", user_id=user_id,
                tenant_id=tenant_id, entity_type="run", entity_id=str(run_id),
                correlation_id=request_id,
            ), session_factory=session_factory,
        )
        ctx = ToolContext(
            user_id=user_id, tenant_id=tenant_id, request_id=request_id, scopes=scopes,
            extra={"shadow_execution": True, "runtime_root_run_id": str(run_id),
                   "runtime_event_logger": journal},
        )
        if a2a:
            ctx.extra["a2a_launch"] = launch_identity
        if direct is not None:
            ctx.chat_id = direct.chat_id
            ctx.extra.update(
                a2a_direct_interactive=True,
                interaction_policy=dict(platform_config.get("interaction_policy") or {}),
                confirmation_tokens=direct.confirmation_tokens,
                a2a_confirmation_task_id=direct.confirmed_task_id,
            )
        if a2a_key is not None:
            # Transient A2A credentials, decrypted in-memory for this run only;
            # the runtime resolves them as overrides for matching source slugs.
            overrides = await RunCredentialService(self.session).load_overrides(a2a_key)
            credential_trace.trace(
                "portal_credentials_bound", a2a_key=a2a_key, run_id=run_id,
                runtime="shadow", source_slugs=sorted(overrides),
            )
            if overrides:
                ctx.extra["run_credential_overrides"] = overrides
        ctx.extra["memory_search_scope_keys"] = scope_context.keys
        ctx.extra["memory_execution_context"] = memory_execution_context(scope_context.keys)
        guard = ShadowExecutionGuardService(
            session_factory, run_id=run_id,
            claim_id=direct.claim.claim_id if direct is not None else claim_id or execution_id,
            invocation_id=invocation_id, durable_claim=direct.claim if direct is not None else None,
        )
        ctx.extra["runtime_execution_guard_service"] = guard
        ctx.set_runtime_deps(RuntimeDependencies(session_factory=session_factory))
        task = TaskRequest(
            task_id=str(run_id if direct is not None else uuid4()), executor=agent.slug,
            intent="Direct A2A invocation" if direct is not None else "Shadow invocation",
            instructions=("Perform your configured mission using the supplied task inputs. "
                          "Follow the output format defined in your configured mission exactly. "
                          "Put the mission result in structured_response: JSON data stays JSON; "
                          "a textual result is a JSON string preserving its content and formatting. "
                          "The completion envelope is internal and is not part of the mission result. "
                          "Represent unknown values as JSON null, not the string None. "
                          "If your configured mission defines a fallback for insufficient input, "
                          "return that fallback in structured_response with completion=fulfilled: "
                          "applying the mission's fallback is a completed task. "
                          "Use unfulfillable only when neither the requested result nor a mission-defined fallback can be produced. "
                          "Use the available tools and sources when needed. No chat history is supplied. "
                          + ("Ask a concise question when necessary. Follow the operation confirmation requirements."
                             if direct is not None
                             else "User interactions are unavailable in this API; do not bypass operation confirmation requirements.")),
            inputs=request.data, scope_context=scope_context.model_payload(),
            interaction_history=direct.answers if direct is not None else [],
            resume_checkpoint=direct.checkpoint if direct is not None else {},
            freshness_policy=(FreshnessPolicy.REQUIRE_RETRIEVAL if version.requires_fresh_retrieval
                              else FreshnessPolicy.ALLOW_MEMORY),
            response_spec=ResponseSpec(mode="structured"),
        )
        state = RuntimeTurnState(
            run_id=run_id, user_id=user_id, tenant_id=tenant_id, goal=task.instructions,
        )
        # Release request reads before the potentially long LLM call. Runtime
        # preflight and journal writes use their own short-lived sessions.
        await self.session.commit()
        agent_journal = journal.for_entity(
            entity_type="agent_execution", entity_id=str(execution_id),
            parent_entity_type="run", parent_entity_id=str(run_id), level=level,
        )
        status = "failed"
        outcome = "failed"
        result_payload = {}
        await self._safe_emit(journal, RuntimeEvent.run_start(
            run_id=str(run_id), agent_slug=agent.slug, agent_version_id=str(version.id),
            agent_version=version.version, **launch_identity,
        ), OrchestrationPhase.PIPELINE)
        await self._safe_emit(agent_journal, RuntimeEvent.agent_start(
            agent_execution_id=str(execution_id), parent_entity_type="run",
            parent_entity_id=str(run_id), agent_slug=agent.slug, task_id=task.task_id,
            task_title="Структурированное поручение", agent_version_id=str(version.id),
            agent_version=version.version,
            agent_type=agent.agent_type, **launch_identity,
            invocation_id=str(invocation_id) if invocation_id else None,
        ), OrchestrationPhase.AGENT)
        try:
            await guard.start()
            receipt = await self.executor.execute_attempt(
                request=task, runtime_state=state, messages=[], ctx=ctx,
                user_id=user_id, tenant_id=tenant_id, platform_config=platform_config,
                agent_version_id=version.id, lifecycle_agent_execution_id=str(execution_id),
                runtime_log_parent={"entity_type": "run", "entity_id": str(run_id)},
            )
            declaration = receipt.declaration
            if declaration.completion_claim != "fulfilled" or declaration.needs:
                outcome = "needs_dependency" if declaration.needs else "unfulfillable"
                raise ExternalServiceError(
                    "Shadow agent did not fulfill the task", details={"error_code": outcome},
                )
            try:
                output = declaration.structured_response
                if a2a and output is None and declaration.answer and declaration.answer.strip():
                    output = declaration.answer
                response = ShadowAgentResponse(agent=agent.slug, result=output)
                # Python's JSON parser accepts NaN/Infinity; the public contract does not.
                json.dumps(response.model_dump(), allow_nan=False)
            except (PydanticValidationError, ValueError, TypeError) as exc:
                raise ExternalServiceError("Shadow agent returned an invalid JSON value") from exc
            await self._safe_emit(agent_journal, RuntimeEvent.status(
                "shadow_result_validated", agent_slug=agent.slug,
                agent_version_id=str(version.id),
            ), OrchestrationPhase.AGENT)
            result = {"structured_response": declaration.structured_response, "completion": "fulfilled"}
            if declaration.structured_response is None:
                result["outputs"] = {"structured_response": None}
            if a2a:
                result["answer"] = declaration.answer
                result["a2a_result"] = response.result
            result_payload = {"result": result}
            outcome = "completed"
            status = "completed"
            return response
        except asyncio.CancelledError:
            status = outcome = "cancelled"
            raise
        except (TaskExecutionError, TaskConfirmationRequired, InteractionRequired, RuntimeExecutionGuardError) as exc:
            details = exc.details if isinstance(exc, TaskExecutionError) else {}
            error_code = getattr(exc, "code", "shadow_confirmation_required")
            if isinstance(exc, (TaskConfirmationRequired, InteractionRequired)):
                outcome = "interaction_required"
                if direct is not None and isinstance(exc, InteractionRequired):
                    status = "paused"
                    raise
                if a2a:
                    needs_confirmation = isinstance(exc, TaskConfirmationRequired) or (
                        isinstance(exc, InteractionRequired) and bool(exc.interaction.operation)
                    )
                    error_code = CONFIRMATION_NOT_ALLOWED if needs_confirmation else INPUT_REQUIRED
            diagnostics = {key: details[key] for key in (
                "status_code", "provider_type", "provider_code", "provider_message", "provider_param",
            ) if details.get(key) is not None}
            await self._safe_emit(agent_journal, RuntimeEvent.error(
                "Shadow agent execution failed",
                error_code=error_code,
                operator_message=details.get("operator_message") or "Shadow agent execution failed",
                **diagnostics,
            ), OrchestrationPhase.AGENT)
            raise ExternalServiceError(
                CONFIRMATION_ERRORS.get(error_code) or details.get("user_message") or "Shadow agent execution failed",
                details={"error_code": error_code,
                         "retryable": bool(getattr(exc, "retryable", False))},
            ) from exc
        except Exception as exc:
            await self._safe_emit(agent_journal, RuntimeEvent.error(
                "Shadow invocation failed", exception_type=type(exc).__name__,
                error_code=(exc.details or {}).get("error_code", "shadow_result_invalid")
                if isinstance(exc, ExternalServiceError) else "shadow_invocation_failed",
            ), OrchestrationPhase.AGENT)
            raise
        finally:
            async def finish_journal() -> None:
                try:
                    await guard.finish()
                except Exception:
                    logger.exception("shadow_guard_finish_failed")
                await self._safe_emit(agent_journal, RuntimeEvent.agent_end(
                    agent_execution_id=str(execution_id), parent_entity_type="run",
                    parent_entity_id=str(run_id), agent_slug=agent.slug,
                    task_id=task.task_id, status=status, outcome=outcome, **result_payload,
                ), OrchestrationPhase.AGENT)
                await self._safe_emit(journal, RuntimeEvent.run_end(
                    run_id=str(run_id), status=status), OrchestrationPhase.PIPELINE)

            terminal_write = asyncio.create_task(finish_journal())
            try:
                await asyncio.shield(terminal_write)
            except asyncio.CancelledError:
                await asyncio.shield(terminal_write)
                raise

    @staticmethod
    def _launch_identity(a2a: bool, a2a_context: dict | None) -> dict:
        """Safe journal identity for the launch source.

        Only external task identifiers travel into the journal. The initiator
        envelope (names, logins, mail) stays in the invocation row and the
        external-request read model, never in the runtime trace.
        """
        identity = {"launch_source": "a2a" if a2a else "shadow_api"}
        if a2a and isinstance(a2a_context, dict):
            for field, source in (("a2a_task_id", "task_id"), ("a2a_conversation_id", "conversation_id")):
                value = a2a_context.get(source)
                if isinstance(value, str) and value.strip():
                    identity[field] = value[:255]
        return identity

    async def resolve_scope_context(self, request: ShadowAgentRequest, *, user_id: UUID, tenant_id: UUID) -> EffectiveScopeContext:
        preferences = MemoryScopePreferencesService(self.session)
        context = {}
        if request.scope_keys is not None:
            try:
                keys = await preferences.validate_keys(request.scope_keys)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
            context = {"focus": {"scope_mode": "replace", "scope_keys": keys}}
        return await preferences.resolve_context(user_id=user_id, tenant_id=tenant_id, chat_context=context)

    @staticmethod
    async def _safe_emit(journal: RuntimeEventLogger, event: RuntimeEvent, phase: OrchestrationPhase) -> None:
        """Journal availability must not replace an invocation result or error."""
        try:
            await journal.emit(event, phase=phase)
        except Exception as exc:
            logger.error("shadow_journal_write_failed event_type=%s error_type=%s",
                         event.type.value, type(exc).__name__)
