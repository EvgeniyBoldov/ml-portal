"""Execute a claimed segment through the normal chat pipeline."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.core.http.clients import LLMClientProtocol
from app.core.config import get_settings
from app.agents.runtime.confirmation import get_confirmation_service
from app.core.db import get_session_factory
from app.models.chat import Chats
from app.models.chat_turn import ChatTurn
from app.models.durable_runtime import DurableRuntimeRun
from app.models.user import Users
from app.repositories.api_tokens_repo import ApiTokensRepository
from app.repositories.factory import AsyncRepositoryFactory
from app.runtime.interaction import InteractionRequired, interaction_from_context
from app.schemas.shadow_agents import ShadowAgentRequest
from app.services.shadow_agent_service import DirectA2AExecution, ShadowAgentService
from app.runtime.a2a_confirmation import CONFIRMATION_ERRORS, CONFIRMATION_NOT_ALLOWED, INPUT_REQUIRED, confirmation_failure
from app.schemas.runtime_continuation import RuntimeResumeRequest
from app.services.chat_stream_service import ChatStreamService
from app.services.durable_runtime_service import (
    DURABLE_CHECKPOINT_VERSION,
    DurableRuntimeClaim,
    DurableRuntimeService,
)
from app.services.runtime_resume_checkpoint_service import RuntimeResumeCheckpointService


class DurableClaimLost(RuntimeError):
    """The segment no longer belongs to this executor."""


class DurableExecutionSegment:
    def __init__(self, session: AsyncSession, claim: DurableRuntimeClaim) -> None:
        self.service = DurableRuntimeService(session)
        self.claim = claim
        self.finished = False
        self.delegated = False
        self.a2a_confirmation_allowed = False
        self.a2a_input_allowed = False

    def a2a_pause_failure(self, context: dict[str, Any] | None) -> dict[str, str] | None:
        interaction = interaction_from_context(context)
        if interaction is None:
            return confirmation_failure(INPUT_REQUIRED)
        operation = interaction.operation
        if interaction.response_schema.get("type") == "string" and operation is None:
            return None if self.a2a_input_allowed else confirmation_failure(INPUT_REQUIRED)
        if not operation or interaction.reason != "waiting_confirmation":
            return confirmation_failure(INPUT_REQUIRED)
        if not self.a2a_confirmation_allowed or operation.get("a2a_target_bound") is not True:
            return confirmation_failure(CONFIRMATION_NOT_ALLOWED)
        return None

    async def fence(self) -> None:
        if await self.service.fence_claim(self.claim.segment_id, self.claim.claim_id) is None:
            raise DurableClaimLost("Durable runtime claim was superseded")

    async def fence_effect(self) -> None:
        async with get_session_factory()() as session:
            await DurableExecutionSegment(session, self.claim).fence()

    async def finish(
        self,
        status: str,
        *,
        context: dict[str, Any] | None = None,
        action: dict[str, Any] | None = None,
        public_payload: dict[str, Any] | None = None,
    ) -> None:
        wake_at = None
        pause_ttl_seconds = None
        pause_id = UUID(str(context["pause_id"])) if context and context.get("pause_id") else None
        if status == "waiting_timer":
            if context is None or pause_id is None:
                raise ValueError("Durable timer pause requires its planner pause ID")
            wake_at = datetime.fromisoformat(context["wake_at"])
            public_payload = (
                {"pause_id": str(pause_id), "content": context["user_update"], "wake_at": context["wake_at"]}
                if context.get("user_update") else None
            )
        elif status in {"waiting_input", "waiting_confirmation"}:
            interaction = interaction_from_context(context)
            if interaction is None:
                raise ValueError("Durable user pause requires a typed interaction")
            if self.delegated:
                settings = get_settings()
                pause_ttl_seconds = (settings.A2A_CONFIRMATION_TTL_SECONDS if status == "waiting_confirmation"
                                     else settings.A2A_INPUT_TTL_SECONDS)
            public_payload = {
                "pause_id": interaction.id,
                "content": interaction.question,
                "interaction": interaction.public(),
            }

        await self.service.complete_segment(
            self.claim, status=status, context=context, action=action,
            wake_at=wake_at, pause_id=pause_id, public_payload=public_payload,
            pause_ttl_seconds=pause_ttl_seconds,
        )
        self.finished = True


async def _build_execution_input(
    session: AsyncSession,
    claim: DurableRuntimeClaim,
    turn: ChatTurn,
    tenant_id: UUID,
    original_request: str,
) -> tuple[str, dict[str, Any], list[str]]:
    meta: dict[str, Any] = {"durable_runtime": True}
    checkpoint_service = RuntimeResumeCheckpointService.from_session(session)
    if not claim.context or not claim.context.get("resume"):
        if claim.attempt > 1:
            goal = await checkpoint_service.resolve_original_goal(claim.run_id)
            if goal:
                meta.update(
                    resumed_from_run_id=str(claim.run_id),
                    resume_checkpoint=checkpoint_service.build(
                        run_id=claim.run_id, agent_slug="", tenant_id=tenant_id, user_id=turn.user_id,
                        chat_id=turn.chat_id, paused_action=None, paused_context=None,
                        resume_action="segment_recovered",
                        source_context_snapshot={"inputs": {"goal": goal, "user_request": original_request}},
                    ),
                )
        return original_request, meta, []

    if claim.context.get("version", 1) != DURABLE_CHECKPOINT_VERSION:
        raise ValueError("Unsupported durable runtime checkpoint version")
    resume = claim.context["resume"]
    context = claim.context["context"]
    paused_action = claim.context.get("action")
    goal = await checkpoint_service.resolve_original_goal(claim.run_id)
    goal = goal or context.get("original_goal") or original_request
    timer = resume["signal_type"] == "timer_elapsed"
    tokens: list[str] = []
    if timer:
        action, content, response = "timer_elapsed", original_request, None
    else:
        resolved, content, response = checkpoint_service.resolve_request(
            RuntimeResumeRequest(action="answer", pause_id=str(resume["pause_id"]), response=resume["payload"]["response"]),
            context,
        )
        action = resolved.value
        interaction = interaction_from_context(context)
        operation = interaction.operation if interaction else None
        fingerprint = (operation or {}).get("operation_fingerprint")
        if resume["signal_type"] == "a2a_confirmation":
            if (response is not True or not fingerprint or not operation
                    or operation.get("a2a_target_bound") is not True or interaction is None):
                raise ValueError("A2A confirmation is missing a bound operation")
            meta["a2a_confirmation_task_id"] = interaction.requester.task_id
        if resume["signal_type"] != "a2a_input" and response is True and fingerprint:
            token, _ = get_confirmation_service().issue(
                fingerprint=fingerprint, user_id=turn.user_id, chat_id=turn.chat_id,
            )
            tokens.append(token)

    checkpoint = checkpoint_service.build(
        run_id=claim.run_id, agent_slug="", tenant_id=tenant_id, user_id=turn.user_id,
        chat_id=turn.chat_id, paused_action=paused_action, paused_context=context,
        resume_action=action, user_input=None if timer else content,
        source_context_snapshot={"inputs": {"goal": goal, "user_request": original_request}},
    )
    if timer:
        checkpoint.update(
            pause_id=str(resume["pause_id"]),
            planned_wake_at=context["wake_at"],
            actual_wake_at=resume["received_at"],
        )
    else:
        checkpoint["interaction_response"] = response
    meta.update(resume_checkpoint=checkpoint, resumed_from_run_id=str(claim.run_id))
    return content, meta, tokens


async def _execute_direct_agent(
    segment: DurableExecutionSegment, *, session: AsyncSession, llm_client: LLMClientProtocol,
    run: DurableRuntimeRun, chat_id: UUID, user_id: UUID, tenant_id: UUID, recipient: dict,
) -> None:
    claim = segment.claim
    request = ShadowAgentRequest.model_validate(run.request_payload["direct_agent"])
    if request.agent != recipient.get("agent"):
        raise ValueError("Direct A2A agent does not match the admitted target")
    saved = claim.context or {}
    answers, checkpoint, tokens = [], {}, []
    confirmed_task_id = None
    if resume := saved.get("resume"):
        context = saved.get("context") or {}
        interaction = interaction_from_context(context)
        if (saved.get("version") != DURABLE_CHECKPOINT_VERSION or interaction is None
                or resume["pause_id"] != interaction.id or interaction.requester.task_id != str(run.id)
                or interaction.requester.agent_slug != request.agent):
            raise ValueError("Direct A2A response does not match the saved interaction")
        value = interaction.validate_response(resume["payload"]["response"])
        if resume["signal_type"] == "a2a_confirmation":
            operation = interaction.operation or {}
            if (value is not True or interaction.reason != "waiting_confirmation"
                    or operation.get("a2a_target_bound") is not True or not operation.get("operation_fingerprint")):
                raise ValueError("Direct A2A confirmation is missing a bound operation")
            token, _ = get_confirmation_service().issue(
                fingerprint=operation["operation_fingerprint"], user_id=user_id, chat_id=chat_id,
            )
            tokens.append(token)
            confirmed_task_id = interaction.requester.task_id
        elif resume["signal_type"] != "a2a_input" or interaction.reason != "waiting_input":
            raise ValueError("Invalid direct A2A response type")
        checkpoint = interaction.checkpoint
        answers = [*context.get("answers", []), {
            "id": interaction.id, "question": interaction.question, "response": value,
        }]

    a2a_key = run.admission_key
    direct = DirectA2AExecution(
        claim=claim, chat_id=chat_id, checkpoint=checkpoint, answers=answers,
        confirmation_tokens=tokens, confirmed_task_id=confirmed_task_id,
    )
    await session.commit()
    await segment.fence_effect()
    try:
        response = await ShadowAgentService(session, llm_client).invoke(
            request, user_id=user_id, tenant_id=tenant_id, scopes=[], request_id=a2a_key,
            a2a=True, a2a_context=recipient, a2a_key=a2a_key, direct=direct,
        )
    except InteractionRequired as exc:
        interaction = exc.interaction
        context = {"pause_id": interaction.id, "interaction": interaction.model_dump(mode="json"), "answers": answers}
        if failure := segment.a2a_pause_failure(context):
            await segment.finish("failed", public_payload=failure)
        else:
            await segment.finish(interaction.reason, context=context)
    except AppError as exc:
        # A revoked grant, disabled agent or terminal executor error should
        # end the run. SQL/lease failures are handled by the durable worker.
        await session.rollback()
        code = exc.details.get("error_code")
        failure = confirmation_failure(code) if isinstance(code, str) and code in CONFIRMATION_ERRORS else {
            "code": "execution_failed", "content": "Не удалось выполнить поручение A2A.",
        }
        await segment.finish("failed", public_payload=failure)
    else:
        await segment.finish("completed", public_payload={"direct_result": response.result})
    await session.commit()


async def execute_claimed_segment(
    claim: DurableRuntimeClaim,
    *,
    session: AsyncSession,
    llm_client: LLMClientProtocol,
    redis_client: Any,
) -> None:
    segment_started_at = datetime.now(timezone.utc)
    segment = DurableExecutionSegment(session, claim)
    run = await session.get(DurableRuntimeRun, claim.run_id)
    turn = await session.get(ChatTurn, claim.chat_turn_id)
    if run is None or turn is None:
        raise DurableClaimLost("Durable runtime run no longer exists")
    a2a_recipient = (run.recipient or {}).get("a2a")
    if isinstance(a2a_recipient, dict):
        segment.delegated = True
        segment.a2a_confirmation_allowed = a2a_recipient.get("allow_confirmation") is True
        segment.a2a_input_allowed = a2a_recipient.get("allow_input") is True

    tenant_id = UUID(str(run.request_payload["tenant_id"]))
    user = await session.get(Users, turn.user_id)
    chat = await session.get(Chats, turn.chat_id)
    memberships = await ApiTokensRepository(session).active_tenant_ids(turn.user_id)
    if user is None or not user.is_enabled or chat is None or chat.owner_id != turn.user_id or str(tenant_id) not in memberships:
        await segment.finish("failed", public_payload={"content": "Доступ к поручению больше недоступен."})
        await session.commit()
        return

    if isinstance(a2a_recipient, dict) and run.request_payload.get("direct_agent") is not None:
        await _execute_direct_agent(
            segment, session=session, llm_client=llm_client, run=run, chat_id=turn.chat_id,
            user_id=turn.user_id, tenant_id=tenant_id, recipient=a2a_recipient,
        )
        return

    content, meta, tokens = await _build_execution_input(
        session, claim, turn, tenant_id, str(run.request_payload["content"]),
    )
    if claim.reason == "timer_elapsed":
        meta["resume_checkpoint"]["segment_started_at"] = segment_started_at.isoformat()
    if request_timezone := run.request_payload.get("timezone"):
        meta["durable_timezone"] = request_timezone
    if referenced_context := run.request_payload.get("referenced_context"):
        meta["durable_reference_context"] = referenced_context
    if isinstance(a2a_recipient, dict):
        # Safe external identity for the runtime journal; the initiator
        # envelope stays in the durable recipient, not the trace.
        meta["a2a"] = {
            key: a2a_recipient[key] for key in ("task_id", "conversation_id")
            if isinstance(a2a_recipient.get(key), str) and a2a_recipient[key]
        }
        if isinstance(run.admission_key, str) and run.admission_key:
            # Non-secret pointer: the orchestrator loads and decrypts the
            # run credentials in-memory; they never reach the journal.
            meta["a2a_credential_key"] = run.admission_key
    chat_id, user_id, turn_id = turn.chat_id, turn.user_id, turn.id
    # Release the connection before pipeline preparation starts.
    await session.commit()
    await segment.fence_effect()

    repositories = AsyncRepositoryFactory(session, tenant_id, user_id)
    stream_service = ChatStreamService(
        session=session, redis=redis_client, llm_client=llm_client,
        chats_repo=repositories.get_chats_repository(),
        messages_repo=repositories.get_chat_messages_repository(),
    )
    async for _ in stream_service.send_message_stream(
        chat_id=str(chat_id), user_id=str(user_id), tenant_id=str(tenant_id),
        content=content, confirmation_tokens=tokens, continuation_meta=meta,
        resumed_turn_id=str(turn_id), persist_user_message=False,
        runtime_run_id=str(claim.run_id), durable_segment=segment,
    ):
        pass
    if not segment.finished:
        raise RuntimeError("Chat pipeline ended without a persisted durable outcome")
