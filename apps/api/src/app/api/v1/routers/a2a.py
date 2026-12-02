"""Shared task interface for platform runs and direct agent invocations."""
import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, JsonValue, StringConstraints, ValidationError
from sqlalchemy import select
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.deps import get_llm_client
from app.api.v1.routers.external_assignments import Principal, Session, _user, authorize_assignment_route
from app.core.config import get_settings
from app.core.exceptions import APIError, AgentNotFoundError, AppError
from app.core.middleware import get_request_id
from app.models.agent import AgentLaunchMode, agent_launch_modes
from app.models.durable_runtime import DurableRuntimeEvent
from app.repositories.api_tokens_repo import ApiTokensRepository
from app.repositories.assignment_integrations import AssignmentIntegrationsRepository
from app.repositories.shadow_invocation_repository import ShadowInvocationRepository
from app.schemas.durable_runtime import AdmitRunRequest
from app.schemas.external_assignment import AssignmentData, Connector, DeliveryConnector, ExternalUser
from app.schemas.memory_scope_preferences import MemoryScopeKeys
from app.schemas.shadow_agents import ShadowAgentRequest
from app.services.agent_service import AgentService
from app.services.a2a_results import result_payload
from app.services.durable_runtime_integration_service import (
    DurableRuntimeIntegrationConflict,
    DurableRuntimeIntegrationService,
    a2a_task_key,
)
from app.services.external_assignment_identity_service import (
    AssignmentIdentityNotLinked,
    ExternalAssignmentIdentityService,
)
from app.services.shadow_agent_service import ShadowAgentService
from app.services.shadow_invocation_service import ShadowInvocationService

logger = logging.getLogger(__name__)


class A2ATaskRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()
        if "POST" not in self.methods:
            return handler

        async def handle(request: Request) -> Response:
            request_id = (get_request_id(request) or "")[:255]
            logger.info(
                "a2a_task_request_received request_id=%r connector_header=%r "
                "content_type=%r content_length=%r authorization_present=%s",
                request_id, request.headers.get("X-Assignment-Connector", "")[:255],
                request.headers.get("Content-Type", "")[:100],
                request.headers.get("Content-Length", "")[:20],
                "Authorization" in request.headers,
            )
            try:
                response = await handler(request)
            except RequestValidationError as exc:
                # Error inputs and unknown field names can contain task or user data.
                issues = [
                    (
                        error["loc"][1] if len(error["loc"]) > 1 and error["loc"][1] in TaskRequest.model_fields
                        else "body",
                        error["type"],
                    )
                    for error in exc.errors()[:10]
                ]
                logger.warning(
                    "a2a_task_request_rejected request_id=%r http_status=422 validation_errors=%r",
                    request_id, issues,
                )
                raise
            except StarletteHTTPException as exc:
                logger.warning(
                    "a2a_task_request_rejected request_id=%r task_id=%r http_status=%s detail=%r",
                    request_id, getattr(request.state, "a2a_task_id", None), exc.status_code, exc.detail,
                )
                raise
            except (AppError, APIError) as exc:
                logger.warning(
                    "a2a_task_request_rejected request_id=%r http_status=%s code=%r",
                    request_id, exc.http_status, exc.code,
                )
                raise
            except Exception as exc:
                logger.error(
                    "a2a_task_request_failed request_id=%r http_status=500 exception_type=%s",
                    request_id, type(exc).__name__,
                )
                raise
            logger.info(
                "a2a_task_request_responded request_id=%r http_status=%s task_id=%r",
                request_id, response.status_code, getattr(request.state, "a2a_task_id", None),
            )
            return response

        return handle


router = APIRouter(prefix="/a2a", tags=["a2a"], route_class=A2ATaskRoute)
TaskIdentifier = Annotated[str, StringConstraints(min_length=1, max_length=255, pattern=r"\S")]
AgentSlug = Annotated[str, StringConstraints(strip_whitespace=True, max_length=255)]


class TaskUser(ExternalUser):
    """Initiator envelope: the source may attach everything it knows about the user.

    Known identity fields stay typed; the rest (name, AD login, timezone, …) travels
    with the task and is stored in the a2a context verbatim.
    """

    model_config = ConfigDict(extra="allow")


class TaskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    task_id: TaskIdentifier
    conversation_id: TaskIdentifier
    source: Connector
    reply_to: DeliveryConnector | None = None
    user: TaskUser
    agent: AgentSlug | None = None
    scope_keys: MemoryScopeKeys | None = None
    data: dict[str, JsonValue]


class AcceptedTask(BaseModel):
    task_id: str


class TaskError(BaseModel):
    code: str
    message: str


class TaskState(AcceptedTask):
    conversation_id: str
    status: str
    event_id: str | None = None
    result: JsonValue = None
    error: TaskError | None = None


async def _resolve_task_user(session: Session, principal: Connector, identity: TaskUser):
    """Resolve the user whose RBAC rights apply to the admitted task.

    Integration keys trust the task envelope: the initiator's confirmed mail
    selects the platform user, and agent/source RBAC is validated for that user
    instead of the connector the request was authenticated with. Static
    connector tokens keep the identity-link mechanism; a task without a mail
    falls back to it as well.
    """
    integration = await AssignmentIntegrationsRepository(session).by_source(principal.key)
    mail = (identity.mail or "").strip().lower()
    if integration is None or not mail:
        return await _user(session, principal, identity, allow_link=True)
    try:
        return await ExternalAssignmentIdentityService(session).resolve_by_mail(principal, identity)
    except AssignmentIdentityNotLinked as exc:
        raise HTTPException(403, detail={"code": "identity_not_linked"}) from exc


async def _launchable_agent_slug(session: Session, slug: str | None) -> str | None:
    """Route the task to a single agent only when that agent serves A2A launches.

    A missing, unknown or non-A2A slug falls back to the whole-planner path: the
    task text stays answerable instead of being rejected.
    """
    if not slug:
        return None
    try:
        agent = await AgentService(session).get_agent_by_slug(slug)
    except AgentNotFoundError:
        return None
    if AgentLaunchMode.A2A not in agent_launch_modes(agent):
        return None
    return agent.slug


@router.post("/tasks", status_code=202, response_model=AcceptedTask)
async def admit_task(body: TaskRequest, session: Session, principal: Principal, request: Request) -> AcceptedTask:
    request.state.a2a_task_id = body.task_id
    request_id = (get_request_id(request) or "")[:255]
    logger.info(
        "a2a_task_envelope request_id=%r task_id=%r conversation_id=%r source=%r principal=%r "
        "agent=%r reply_to=%r has_clouds_id=%s has_mail=%s has_scope_keys=%s has_text=%s",
        request_id, body.task_id, body.conversation_id, body.source.key, principal.key,
        body.agent, body.reply_to.key if body.reply_to is not None else None,
        body.user.clouds is not None, bool(body.user.mail), body.scope_keys is not None, "text" in body.data,
    )
    if principal != body.source:
        raise HTTPException(403, detail={"code": "source_not_allowed"})
    launch_slug = await _launchable_agent_slug(session, body.agent)
    direct = launch_slug is not None
    logger.info("a2a_task_target request_id=%r direct=%s agent=%r", request_id, direct, launch_slug)
    settings = get_settings()
    if direct and body.reply_to is not None:
        raise HTTPException(422, "Direct agent tasks use polling")
    if not direct:
        if not settings.DURABLE_RUNTIME_ENABLED:
            raise HTTPException(503, "Durable runtime admission is disabled")
        if body.scope_keys is not None:
            raise HTTPException(422, "scope_keys is supported for direct agent tasks")
        if body.reply_to is not None:
            await authorize_assignment_route(session, principal, body.source, body.reply_to)
            if body.reply_to.key not in settings.A2A_RESULT_ROUTES:
                raise HTTPException(503, detail={"code": "a2a_result_route_unavailable"})

    user = await _resolve_task_user(session, principal, body.user)
    tenant_ids = await ApiTokensRepository(session).active_tenant_ids(user.id)
    if not tenant_ids:
        raise HTTPException(403, detail={"code": "tenant_required"})
    tenant_id = UUID(tenant_ids[0])
    service = DurableRuntimeIntegrationService(session)
    key = a2a_task_key(principal.key, body.task_id)
    await service.runs.lock_admission_key(key)
    invocation = await ShadowInvocationRepository(session).by_a2a_key(key)

    if direct:
        payload = ShadowAgentRequest(agent=launch_slug, data=body.data, scope_keys=body.scope_keys)
        context = body.model_dump(mode="json", exclude={"data", "scope_keys"})
        if invocation is not None:
            if (invocation.a2a_context != context or invocation.user_id != user.id
                    or invocation.request_fingerprint != ShadowInvocationService.request_fingerprint(payload)):
                raise HTTPException(409, "Task ID was already used with different content")
        elif await service.runs.get_run_by_admission_key(key) is not None:
            raise HTTPException(409, "Task ID was already used with another target")
        else:
            await ShadowInvocationService(session, ShadowAgentService(session, get_llm_client())).enqueue(
                payload, user_id=user.id, tenant_id=tenant_id, scopes=[], request_id=key,
                a2a_key=key, a2a_context=context,
            )
    else:
        if invocation is not None:
            raise HTTPException(409, "Task ID was already used with another target")
        try:
            data = AssignmentData.model_validate(body.data)
            admission = AdmitRunRequest(
                event_id=body.task_id,
                text=data.text,
                timezone=data.timezone,
                referenced_context=data.referenced_context,
                address={
                    "integration_id": principal.key,
                    "workspace_id": principal.id,
                    "conversation_id": body.conversation_id,
                    "thread_id": body.task_id,
                    "source_message_id": body.task_id,
                },
            )
        except ValidationError as exc:
            logger.warning(
                "a2a_platform_task_data_invalid request_id=%r validation_errors=%r",
                request_id,
                [
                    (error["loc"][0] if error["loc"] and error["loc"][0] in AssignmentData.model_fields
                     else "data", error["type"])
                    for error in exc.errors(include_input=False)[:10]
                ],
            )
            raise HTTPException(422, "Invalid platform task data") from exc

        # Keep the envelope compatible with platform tasks admitted before the agent
        # field routing was added: the planner path ignores the requested slug.
        context = body.model_dump(mode="json", exclude={"data", "agent", "scope_keys"})
        try:
            accepted = await service.admit(
                admission, owner_user_id=user.id, tenant_id=tenant_id, a2a_context=context,
            )
        except DurableRuntimeIntegrationConflict as exc:
            raise HTTPException(409, str(exc)) from exc

    await session.commit()
    if not direct:
        logger.info("a2a_task_accepted task_id=%r run_id=%s connector=%s", body.task_id, accepted.run_id, principal.key)
    return AcceptedTask(task_id=body.task_id)


async def _authorize_read(session: Session, principal: Principal, context: dict, owner: UUID, tenant: str) -> None:
    user = await _user(session, principal, TaskUser.model_validate(context["user"]))
    if user.id != owner:
        raise HTTPException(404, "Task not found")
    if tenant not in await ApiTokensRepository(session).active_tenant_ids(owner):
        raise HTTPException(403, detail={"code": "tenant_required"})


@router.get("/tasks/{task_id:path}", response_model=TaskState, response_model_exclude_unset=True)
async def get_task(
    task_id: Annotated[str, Path(min_length=1, max_length=255)],
    session: Session,
    principal: Principal,
    response: Response,
) -> TaskState:
    response.headers["Cache-Control"] = "no-store"
    key = a2a_task_key(principal.key, task_id)
    invocation = await ShadowInvocationRepository(session).by_a2a_key(key)
    if invocation is not None:
        context = invocation.a2a_context
        await _authorize_read(session, principal, context, invocation.user_id, str(invocation.tenant_id))
        identity = {"task_id": task_id, "conversation_id": context["conversation_id"]}
        if invocation.status == "completed":
            return TaskState(**identity, status="succeeded", event_id=str(invocation.id), result=invocation.result)
        if invocation.status == "failed":
            return TaskState(**identity, status="failed", event_id=str(invocation.id), error=TaskError(
                code="execution_failed", message=invocation.error or "Не удалось выполнить поручение.",
            ))
        return TaskState(**identity, status=invocation.status)

    run = await DurableRuntimeIntegrationService(session).runs.get_run_by_admission_key(key)
    context = (run.recipient or {}).get("a2a") if run is not None else None
    if not context:
        raise HTTPException(404, "Task not found")
    await _authorize_read(session, principal, context, run.owner_user_id, run.request_payload["tenant_id"])
    if run.status in {"completed", "failed", "cancelled"}:
        event = await session.scalar(select(DurableRuntimeEvent).where(
            DurableRuntimeEvent.run_id == run.id, DurableRuntimeEvent.kind == run.status,
        ).order_by(DurableRuntimeEvent.sequence.desc()).limit(1))
        if event is not None:
            return TaskState.model_validate(result_payload(event))
        raise HTTPException(503, "Terminal task result is unavailable")
    return TaskState(task_id=task_id, conversation_id=context["conversation_id"], status=run.status)
