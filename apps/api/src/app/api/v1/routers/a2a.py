"""Shared task interface for platform runs and direct agent invocations."""
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, StrictStr, StringConstraints, ValidationError, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.deps import bearer_security, db_uow, get_bearer_user, get_llm_client
from app.core.config import get_settings
from app.core import credential_trace
from app.core.exceptions import APIError, AgentNotFoundError, AppError, CryptoError
from app.core.middleware import get_request_id
from app.models.agent import AgentLaunchMode, agent_launch_modes
from app.models.durable_runtime import DurableRuntimeEvent, DurableRuntimePause, DurableRuntimeRun
from app.repositories.api_tokens_repo import ApiTokensRepository
from app.models.assignment_integration import AssignmentIntegration
from app.repositories.shadow_invocation_repository import ShadowInvocationRepository
from app.repositories.tool_instance_repository import ToolInstanceRepository
from app.models.user import Users
from app.runtime.a2a_confirmation import CONFIRMATION_ERRORS, MAX_INPUT_LENGTH
from app.runtime.interaction import interaction_from_context
from app.schemas.durable_runtime import AdmitRunRequest
from app.schemas.external_assignment import AssignmentData, Connector, DeliveryConnector, ExternalUser
from app.schemas.memory_scope_preferences import MemoryScopeKeys
from app.schemas.shadow_agents import ShadowAgentRequest
from app.services.agent_service import AgentService
from app.services.a2a_results import result_payload
from app.services.a2a_run_token_crypto import decrypt_run_credential
from app.services.credential_service import CredentialError, CredentialService
from app.services.mcp_direct_auth import is_direct_mcp_provider, run_credential_headers
from app.services.run_credential_service import RunCredentialInput, RunCredentialService
from app.services.durable_runtime_integration_service import (
    DurableRuntimeIntegrationConflict,
    DurableRuntimeIntegrationService,
    a2a_task_key,
)
from app.services.durable_runtime_service import DurableRuntimeConflict, DurableRuntimeResponseFormatError
from app.services.assignment_integrations import (
    AssignmentIntegrationsService, IntegrationRuntimeOwnerUnavailable, TOKEN_PREFIX,
)
from app.services.external_assignment_identity_service import (
    AssignmentIdentityDisabled, AssignmentIdentityNotLinked, ExternalAssignmentIdentityService,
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
                "a2a_task_request_received request_id=%r "
                "content_type=%r content_length=%r authorization_present=%s",
                request_id,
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
                code = exc.detail.get("code") if isinstance(exc.detail, dict) else None
                logger.warning(
                    "a2a_task_request_rejected request_id=%r task_id=%r http_status=%s code=%r",
                    request_id, getattr(request.state, "a2a_task_id", None), exc.status_code, code,
                )
                raise
            except (AppError, APIError) as exc:
                logger.warning(
                    "a2a_task_request_rejected request_id=%r task_id=%r http_status=%s code=%r",
                    request_id, getattr(request.state, "a2a_task_id", None), exc.http_status, exc.code,
                )
                raise
            except Exception as exc:
                logger.error(
                    "a2a_task_request_failed request_id=%r task_id=%r http_status=500 exception_type=%s",
                    request_id, getattr(request.state, "a2a_task_id", None), type(exc).__name__,
                )
                raise
            logger.info(
                "a2a_task_request_responded request_id=%r http_status=%s task_id=%r",
                request_id, response.status_code, getattr(request.state, "a2a_task_id", None),
            )
            return response

        return handle


router = APIRouter(prefix="/a2a", tags=["a2a"], route_class=A2ATaskRoute)
Session = Annotated[AsyncSession, Depends(db_uow)]
TaskIdentifier = Annotated[str, StringConstraints(min_length=1, max_length=255, pattern=r"\S")]
AgentSlug = Annotated[str, StringConstraints(strip_whitespace=True, max_length=255)]


class TaskUser(ExternalUser):
    """Initiator envelope: the source may attach everything it knows about the user.

    Known identity fields stay typed; the rest (name, AD login, timezone, …) travels
    with the task and is stored in the a2a context verbatim.
    """

    model_config = ConfigDict(extra="allow")


class TaskCredential(BaseModel):
    """Run-scoped credential for one data source, encrypted in transit.

    The token field carries a base64 blob produced with a key derived from the
    caller's request bearer token (see app.services.a2a_run_token_crypto); it
    is decryptable only for this task by this caller. The payload itself is
    validated against auth_type at admission and re-encrypted with the server
    key before storage.
    """

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    source_slug: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
    auth_type: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
    token: Annotated[str, StringConstraints(min_length=1, max_length=4096)]


class TaskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    task_id: TaskIdentifier
    conversation_id: TaskIdentifier
    # Older gateways still send source. The bearer principal owns the task.
    source: Connector | None = Field(default=None, exclude=True)
    reply_to: DeliveryConnector | None = None
    user: TaskUser | None = None
    agent: AgentSlug | None = None
    scope_keys: MemoryScopeKeys | None = None
    allow_confirmation: StrictBool = False
    allow_input: StrictBool = False
    # Transient credentials for external data sources, used as run-scoped
    # overrides during execution. Excluded from the stored a2a context: the
    # ciphertext is per-encryption random and must not affect task identity.
    credentials: Annotated[list[TaskCredential] | None, Field(max_length=16)] = Field(
        default=None, exclude=True,
    )
    data: dict[str, JsonValue]


class AcceptedTask(BaseModel):
    task_id: str


class TaskError(BaseModel):
    code: str
    message: str


class TaskInteraction(BaseModel):
    pause_id: UUID
    question: str
    expires_at: datetime


class TaskResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: TaskIdentifier
    pause_id: UUID
    value: StrictBool | StrictStr

    @field_validator("value")
    @classmethod
    def check_text_bounds(cls, value: bool | str) -> bool | str:
        if isinstance(value, str):
            if not 1 <= len(value.strip()) <= MAX_INPUT_LENGTH:
                raise ValueError(f"Text response must contain 1 to {MAX_INPUT_LENGTH} characters after trimming")
            try:
                if b"\0" in value.encode("utf-8"):
                    raise ValueError("Text response must not contain a NUL character")
            except UnicodeEncodeError as exc:
                raise ValueError("Text response must be valid Unicode") from exc
        return value


class TaskState(AcceptedTask):
    conversation_id: str
    status: str
    event_id: str | None = None
    result: JsonValue = None
    error: TaskError | None = None
    confirmation: TaskInteraction | None = None
    input: TaskInteraction | None = None


@dataclass(frozen=True)
class TaskPrincipal:
    namespace: str
    owner_id: UUID | None
    integration: AssignmentIntegration | None = None
    # Raw bearer token that authenticated the task. Request-scoped: used only
    # to decrypt run credentials at the admission boundary, never persisted.
    raw_token: str | None = None


async def authenticate_task(
    request: Request, session: Session,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_security)],
) -> TaskPrincipal:
    error = HTTPException(401, "Invalid A2A credentials", headers={"WWW-Authenticate": "Bearer"})
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise error
    token = credentials.credentials
    if token.startswith(TOKEN_PREFIX):
        integration = await AssignmentIntegrationsService(session).authenticate(token)
        if integration is None:
            raise error
        return TaskPrincipal(f"integration:{integration.id}", integration.runtime_user_id, integration, token)
    user = await get_bearer_user(request, credentials)
    return TaskPrincipal(f"user:{user.id}", UUID(user.id), raw_token=token)


Principal = Annotated[TaskPrincipal, Depends(authenticate_task)]


async def _route_agent(session: Session, body: TaskRequest) -> tuple[str | None, str]:
    """Use the planner only when the request omits the agent field."""
    if "agent" not in body.model_fields_set:
        return None, "missing_slug"
    slug = body.agent
    if not slug:
        raise HTTPException(422, detail={"code": "a2a_agent_slug_required"})
    try:
        agent = await AgentService(session).get_agent_by_slug(slug)
    except AgentNotFoundError as exc:
        raise HTTPException(404, detail={"code": "a2a_agent_not_found"}) from exc
    if AgentLaunchMode.A2A not in agent_launch_modes(agent):
        raise HTTPException(422, detail={"code": "a2a_agent_mode_disabled"})
    return agent.slug, "a2a_agent"


async def _match_on_behalf_user(
    session: Session, integration: AssignmentIntegration, user: TaskUser, task_id: str,
) -> tuple[Users | None, str]:
    """Use an existing connector identity link, then try the asserted email."""
    if user.clouds is not None:
        kind, separator, connector_id = integration.source.partition(":")
        source = Connector(type=kind, id=connector_id) if separator else Connector(id=kind)
        try:
            matched = await ExternalAssignmentIdentityService(session).resolve(source, user)
            logger.info("a2a_initiator_match task_id=%r method=huid result=matched", task_id)
            return matched, "matched"
        except AssignmentIdentityDisabled:
            logger.info("a2a_initiator_match task_id=%r method=huid result=disabled", task_id)
            return None, "disabled"
        except AssignmentIdentityNotLinked:
            logger.info("a2a_initiator_match task_id=%r method=huid result=no_usable_link", task_id)
    mail = (user.mail or "").strip().lower()
    if not mail:
        logger.info("a2a_initiator_match task_id=%r method=mail result=missing", task_id)
        return None, "missing_mail"
    matches = (await session.scalars(select(Users).where(
        Users.auth_provider != "integration",
        func.lower(func.trim(Users.email)) == mail,
    ).limit(2))).all()
    result = ("no_match" if not matches else "ambiguous" if len(matches) > 1
              else "matched" if matches[0].is_enabled else "disabled")
    logger.info("a2a_initiator_match task_id=%r method=mail mail_has_domain=%s result=%s",
                task_id, bool(mail.partition("@")[2]), result)
    return (matches[0] if result == "matched" else None), result


async def _resolve_task_credentials(
    session: Session, principal: TaskPrincipal, body: TaskRequest,
) -> list[RunCredentialInput]:
    """Decrypt and validate task credentials at the admission boundary.

    The request bearer token is available only here, so decryption cannot be
    deferred to the worker. Everything that can be checked upfront — slug,
    auth type, payload shape — is checked now instead of failing mid-run.
    Works for integration tokens and for personal tokens: the override then
    wins over that user's own stored credentials for the matched source.
    """
    if not principal.raw_token:
        credential_trace.trace("portal_a2a_credential_rejected", task_id=body.task_id, reason="missing_bearer")
        raise HTTPException(422, "Task credentials require a bearer token principal")
    validator = CredentialService(session)
    instance_repo = ToolInstanceRepository(session)
    items: list[RunCredentialInput] = []
    seen: set[str] = set()
    for credential in body.credentials or []:
        if credential.source_slug in seen:
            raise HTTPException(422, f"Duplicate source_slug {credential.source_slug!r} in task credentials")
        seen.add(credential.source_slug)
        instance = await instance_repo.get_by_slug(credential.source_slug)
        if instance is None or not instance.is_active:
            credential_trace.trace(
                "portal_a2a_credential_rejected", task_id=body.task_id, source_slug=credential.source_slug,
                reason="source_inactive" if instance is not None else "source_missing",
            )
            raise HTTPException(422, f"Unknown source_slug {credential.source_slug!r}")
        try:
            payload = decrypt_run_credential(
                bearer_token=principal.raw_token,
                task_id=body.task_id,
                blob=credential.token,
            )
        except CryptoError:
            credential_trace.trace(
                "portal_a2a_credential_rejected", task_id=body.task_id, source_slug=credential.source_slug,
                reason="transit_decrypt_failed",
            )
            raise HTTPException(
                422,
                "Task credential could not be decrypted for this task; "
                "encrypt it with the request bearer token key for this task_id",
            )
        if credential_trace.enabled():
            credential_trace.trace(
                "portal_a2a_credential_decrypted", task_id=body.task_id,
                instance_id=instance.id, direct_mcp=is_direct_mcp_provider(instance),
                **credential_trace.credential_fields(credential.source_slug, credential.auth_type, payload),
            )
        try:
            validator.validate_credential_payload(credential.auth_type, payload)
        except CredentialError as exc:
            raise HTTPException(422, f"Invalid task credential for {credential.source_slug!r}: {exc}") from exc
        if is_direct_mcp_provider(instance):
            # Direct MCP providers deliver this credential as an arbitrary named
            # header, so the payload must name a safe header up front. Validating
            # here (where the error can still be returned to the caller) instead
            # of only at call time avoids failing a task mid-run.
            try:
                run_credential_headers(credential.auth_type, payload)
            except ValueError as exc:
                raise HTTPException(
                    422, f"Invalid task credential for {credential.source_slug!r}: {exc}",
                ) from exc
        items.append(RunCredentialInput(
            source_slug=credential.source_slug,
            auth_type=credential.auth_type,
            payload=payload,
        ))
    return items


def _validate_planner_task(body: TaskRequest, principal: TaskPrincipal, request_id: str) -> AdmitRunRequest:
    try:
        data = AssignmentData.model_validate(body.data)
        admission = AdmitRunRequest(
            event_id=body.task_id,
            text=data.text,
            timezone=data.timezone,
            referenced_context=data.referenced_context,
            address={
                "integration_id": principal.namespace,
                "workspace_id": principal.namespace,
                "conversation_id": body.conversation_id,
                "thread_id": body.task_id,
                "source_message_id": body.task_id,
            },
        )
    except ValidationError as exc:
        logger.warning(
            "a2a_platform_task_data_invalid request_id=%r task_id=%r validation_errors=%r",
            request_id, body.task_id,
            [
                (error["loc"][0] if error["loc"] and error["loc"][0] in AssignmentData.model_fields
                 else "data", error["type"])
                for error in exc.errors(include_input=False)[:10]
            ],
        )
        raise HTTPException(422, "Invalid platform task data") from exc

    if body.scope_keys is not None:
        raise HTTPException(422, "scope_keys is supported for direct agent tasks")
    settings = get_settings()
    reply_key = body.reply_to.key if body.reply_to else None
    if reply_key is not None:
        integration = principal.integration
        if integration is None or reply_key not in settings.ASSIGNMENT_REPLY_ROUTES.get(
            integration.source, [integration.source],
        ):
            raise HTTPException(403, detail={"code": "reply_channel_not_allowed"})
    if not settings.DURABLE_RUNTIME_ENABLED:
        raise APIError("a2a_runtime_disabled", "Durable runtime admission is disabled", http_status=503)
    if reply_key is not None and reply_key not in settings.A2A_RESULT_ROUTES:
        logger.warning("a2a_result_route_missing request_id=%r task_id=%r reply_key=%r",
                       request_id, body.task_id, reply_key)
        raise APIError("a2a_result_route_unavailable", "A2A result route is unavailable", http_status=503)
    return admission


async def _execution_owner(
    session: Session, principal: TaskPrincipal, user: TaskUser | None, request_id: str, task_id: str,
) -> tuple[UUID, UUID, Users | None]:
    owner_id = principal.owner_id
    on_behalf: Users | None = None
    if principal.integration is not None:
        if user is not None:
            on_behalf, result = await _match_on_behalf_user(session, principal.integration, user, task_id)
            if on_behalf is None:
                fallback = (
                    result in {"missing_mail", "no_match"}
                    and get_settings().A2A_ALLOW_UNMATCHED_USER_FALLBACK
                )
                logger.warning(
                    "a2a_initiator_unresolved request_id=%r task_id=%r principal=%s source=%r "
                    "result=%s decision=%s user_fields=%r user_clouds=%r user_mail=%r",
                    request_id, task_id, principal.namespace, principal.integration.source,
                    result, "use_integration" if fallback else "reject",
                    sorted(user.model_fields_set), str(user.clouds) if user.clouds is not None else None, user.mail,
                )
                if result == "disabled":
                    raise APIError("a2a_user_disabled", "A2A initiator account is disabled", http_status=403)
                if not fallback:
                    raise APIError("a2a_user_unresolved", "A2A initiator could not be identified", http_status=403)
        if on_behalf is not None:
            owner_id = on_behalf.id
        else:
            try:
                owner_id, tenant_id = await AssignmentIntegrationsService(session).ensure_runtime_owner(
                    principal.integration,
                )
            except IntegrationRuntimeOwnerUnavailable as exc:
                logger.warning("a2a_integration_owner_unavailable request_id=%r task_id=%r principal=%s reason=%s",
                               request_id, task_id, principal.namespace, exc)
                raise HTTPException(403, detail={"code": "tenant_required"}) from exc
            return owner_id, tenant_id, None
    if owner_id is None:
        raise HTTPException(403, detail={"code": "tenant_required"})
    tenant_ids = await ApiTokensRepository(session).active_tenant_ids(owner_id)
    if not tenant_ids:
        raise HTTPException(403, detail={"code": "tenant_required"})
    return owner_id, UUID(tenant_ids[0]), on_behalf


@router.post("/tasks", status_code=202, response_model=AcceptedTask)
async def admit_task(body: TaskRequest, session: Session, principal: Principal, request: Request) -> AcceptedTask:
    request.state.a2a_task_id = body.task_id
    request_id = (get_request_id(request) or "")[:255]
    launch_slug, route_reason = await _route_agent(session, body)
    logger.info(
        "a2a_task_target request_id=%r task_id=%r principal=%s requested_agent=%r target=%s reason=%s",
        request_id, body.task_id, principal.namespace, body.agent, "agent" if launch_slug else "planner", route_reason,
    )
    interactive = body.allow_confirmation or body.allow_input
    direct_interactive = launch_slug is not None and interactive
    if launch_slug is not None and body.reply_to is not None:
        raise HTTPException(422, "Direct agent tasks use polling")
    service = DurableRuntimeIntegrationService(session)
    key = a2a_task_key(principal.namespace, body.task_id)
    if credential_trace.enabled():
        credential_trace.trace(
            "portal_a2a_post", request_id=request_id, task_id=body.task_id, a2a_key=key,
            principal=principal.namespace, conversation_id=body.conversation_id, agent=body.agent,
            a2a_bearer_fp=credential_trace.fingerprint(principal.raw_token),
            data_fields=sorted(body.data), credentials=[{
                "source_slug": item.source_slug, "auth_type": item.auth_type,
                "blob_fp": credential_trace.fingerprint(item.token),
            } for item in (body.credentials or [])],
        )
    await service.runs.lock_admission_key(key)
    invocation = await ShadowInvocationRepository(session).by_a2a_key(key)
    if (launch_slug is None or direct_interactive) and invocation is not None:
        raise HTTPException(409, "Task ID was already used with another target")
    direct_request = None
    if direct_interactive:
        if not get_settings().DURABLE_RUNTIME_ENABLED:
            raise APIError("a2a_runtime_disabled", "Durable runtime admission is disabled", http_status=503)
        direct_request = ShadowAgentRequest(agent=launch_slug, data=body.data, scope_keys=body.scope_keys)
        admission = AdmitRunRequest(
            event_id=body.task_id,
            text="Direct A2A agent task",
            address={
                "integration_id": principal.namespace,
                "workspace_id": principal.namespace,
                "conversation_id": body.conversation_id,
                "thread_id": body.task_id,
                "source_message_id": body.task_id,
            },
        )
    else:
        admission = _validate_planner_task(body, principal, request_id) if launch_slug is None else None
    owner_id, tenant_id, on_behalf = await _execution_owner(
        session, principal, body.user, request_id, body.task_id,
    )
    identity = "on_behalf_of" if on_behalf else "integration" if principal.integration else "user"
    logger.info(
        "a2a_task_execution_owner request_id=%r task_id=%r identity=%s user_id=%s tenant_id=%s "
        "huid_present=%s mail_present=%s credential_source_slugs=%r",
        request_id, body.task_id, identity, owner_id, tenant_id,
        body.user is not None and body.user.clouds is not None,
        bool(body.user and (body.user.mail or "").strip()),
        [item.source_slug for item in (body.credentials or [])],
    )
    # Validate task credentials before anything is written: a bad credential
    # must reject the whole admission, not leave an accepted task behind.
    run_credentials = (
        await _resolve_task_credentials(session, principal, body) if body.credentials else []
    )
    excluded = {"data", "scope_keys", "allow_confirmation", "allow_input"}
    if launch_slug is None:
        excluded.add("agent")
    if direct_interactive:
        # Credentials refresh independently of the idempotent invocation.
        excluded.add("credentials")
    context = body.model_dump(mode="json", exclude=excluded)
    if body.allow_confirmation:
        context["allow_confirmation"] = True
    if body.allow_input:
        context["allow_input"] = True
    if on_behalf is not None:
        # The owning integration can poll or respond to this task on behalf of the user.
        context["on_behalf_of"] = str(on_behalf.id)

    if admission is None:
        payload = ShadowAgentRequest(agent=launch_slug, data=body.data, scope_keys=body.scope_keys)
        if invocation is not None:
            if (invocation.a2a_context != context or invocation.user_id != owner_id
                    or invocation.request_fingerprint != ShadowInvocationService.request_fingerprint(payload)):
                raise HTTPException(409, "Task ID was already used with different content")
        elif await service.runs.get_run_by_admission_key(key) is not None:
            raise HTTPException(409, "Task ID was already used with another target")
        else:
            await ShadowInvocationService(session, ShadowAgentService(session, get_llm_client())).enqueue(
                payload, user_id=owner_id, tenant_id=tenant_id, scopes=[], request_id=key,
                a2a_key=key, a2a_context=context,
            )
    else:
        if direct_request is not None:
            await ShadowAgentService(session, get_llm_client()).validate(
                direct_request, user_id=owner_id, tenant_id=tenant_id, a2a=True,
            )
        try:
            accepted = await service.admit(
                admission, owner_user_id=owner_id, tenant_id=tenant_id, a2a_context=context,
                direct_agent=direct_request.model_dump(mode="json", by_alias=True) if direct_request is not None else None,
            )
        except DurableRuntimeIntegrationConflict as exc:
            raise HTTPException(409, str(exc)) from exc

    if run_credentials:
        # Replace semantics keep A2A retries working with refreshed
        # short-lived tokens under the same admission key.
        await RunCredentialService(session).store(a2a_key=key, items=run_credentials)
    await session.commit()
    if credential_trace.enabled():
        credential_trace.trace(
            "portal_a2a_committed", task_id=body.task_id, a2a_key=key, http_status=202,
            target="agent" if launch_slug is not None else "planner",
            run_id=accepted.run_id if admission is not None else None,
            credentials=[credential_trace.credential_fields(item.source_slug, item.auth_type, item.payload)
                         for item in run_credentials],
        )
    if admission is not None:
        logger.info("a2a_task_accepted task_id=%r run_id=%s connector=%s", body.task_id, accepted.run_id, principal.namespace)
    return AcceptedTask(task_id=body.task_id)


async def _authorize_read(
    session: Session, principal: TaskPrincipal, owner: UUID, tenant: str,
    context: dict | None = None,
) -> None:
    allowed = {principal.owner_id}
    if principal.integration is not None and isinstance(context, dict):
        # The task was admitted on behalf of a portal user: the owning
        # integration may still poll its own task.
        on_behalf = context.get("on_behalf_of")
        if isinstance(on_behalf, str):
            try:
                allowed.add(UUID(on_behalf))
            except ValueError:
                pass
    if owner not in allowed:
        raise HTTPException(404, "Task not found")
    if tenant not in await ApiTokensRepository(session).active_tenant_ids(owner):
        raise HTTPException(403, detail={"code": "tenant_required"})


@router.get("/tasks/{task_id:path}", response_model=TaskState, response_model_exclude_unset=True)
async def get_task(
    task_id: Annotated[str, Path(min_length=1, max_length=255)],
    session: Session,
    principal: Principal,
    response: Response,
    request: Request,
) -> TaskState:
    response.headers["Cache-Control"] = "no-store"
    key = a2a_task_key(principal.namespace, task_id)
    invocation = await ShadowInvocationRepository(session).by_a2a_key(key)
    if invocation is not None:
        context = invocation.a2a_context
        await _authorize_read(
            session, principal, invocation.user_id, str(invocation.tenant_id), context,
        )
        identity = {"task_id": task_id, "conversation_id": context["conversation_id"]}
        if invocation.status == "completed":
            return TaskState(**identity, status="succeeded", event_id=str(invocation.id), result=invocation.result)
        if invocation.status == "failed":
            code = invocation.result.get("code") if isinstance(invocation.result, dict) else None
            return TaskState(**identity, status="failed", event_id=str(invocation.id), error=TaskError(
                code=code if isinstance(code, str) and code in CONFIRMATION_ERRORS else "execution_failed",
                message=invocation.error or "Не удалось выполнить поручение.",
            ))
        return TaskState(**identity, status=invocation.status)

    row = (await session.execute(
        select(DurableRuntimeRun, DurableRuntimePause)
        .outerjoin(DurableRuntimePause, (DurableRuntimePause.run_id == DurableRuntimeRun.id)
                   & (DurableRuntimePause.status == "active"))
        .where(DurableRuntimeRun.admission_key == key)
    )).one_or_none()
    if row is None or not (context := (row[0].recipient or {}).get("a2a")):
        raise HTTPException(404, "Task not found")
    run, pause = row
    await _authorize_read(session, principal, run.owner_user_id, run.request_payload["tenant_id"], context)
    if run.status in {"completed", "failed", "cancelled"}:
        event = await session.scalar(select(DurableRuntimeEvent).where(
            DurableRuntimeEvent.run_id == run.id, DurableRuntimeEvent.kind == run.status,
        ).order_by(DurableRuntimeEvent.sequence.desc()).limit(1))
        if event is not None:
            return TaskState.model_validate(result_payload(event))
        logger.warning(
            "a2a_terminal_result_unavailable request_id=%r task_id=%r run_id=%s status=%s http_status=503",
            get_request_id(request), task_id, run.id, run.status,
        )
        raise APIError("a2a_terminal_result_unavailable", "Terminal task result is unavailable", http_status=503)
    state = TaskState(task_id=task_id, conversation_id=context["conversation_id"], status=run.status)
    if run.status in {"waiting_confirmation", "waiting_input"}:
        field = "input" if run.status == "waiting_input" else "confirmation"
        if context.get(f"allow_{field}") is not True:
            return state
        interaction = interaction_from_context(pause.payload.get("context")) if pause is not None else None
        if interaction is None or pause.kind != run.status or interaction.reason != run.status or pause.wake_at is None:
            raise APIError(f"a2a_{field}_unavailable", "Active interaction is unavailable", http_status=503)
        public_pause = TaskInteraction(
            pause_id=pause.id, question=interaction.question, expires_at=pause.wake_at.astimezone(timezone.utc),
        )
        if field == "input":
            state.input = public_pause
        else:
            state.confirmation = public_pause
    return state


@router.post("/tasks/{task_id:path}/responses", status_code=202, response_model=AcceptedTask)
async def respond_to_task(
    task_id: Annotated[str, Path(min_length=1, max_length=255)],
    body: TaskResponse,
    session: Session,
    principal: Principal,
    request: Request,
) -> AcceptedTask:
    request.state.a2a_task_id = task_id
    runs = DurableRuntimeIntegrationService(session).runs
    run = await runs.get_run_by_admission_key(a2a_task_key(principal.namespace, task_id))
    context = (run.recipient or {}).get("a2a") if run is not None else None
    if not context:
        raise HTTPException(404, "Task not found")
    await _authorize_read(session, principal, run.owner_user_id, run.request_payload["tenant_id"], context)
    kind = "input" if isinstance(body.value, str) else "confirmation"
    payload = {"response": body.value, "pause_id": str(body.pause_id)}
    if isinstance(body.value, str):
        # Compare retries against the original value while passing normalized text to the runtime.
        payload["response_digest"] = sha256(body.value.encode("utf-8")).hexdigest()
        payload["response"] = body.value.strip()
    try:
        await runs.accept_signal(
            # Keep one event namespace for both interactions and for old confirmations.
            run.id, event_key=a2a_task_key("confirmation", body.event_id),
            signal_type=f"a2a_{kind}", payload=payload,
            pause_id=body.pause_id, actor_user_id=run.owner_user_id,
        )
    except DurableRuntimeResponseFormatError as exc:
        raise APIError("invalid_a2a_response", str(exc), http_status=422) from exc
    except DurableRuntimeConflict as exc:
        conflict_kind = {"waiting_input": "input", "waiting_confirmation": "confirmation"}.get(exc.pause_kind, kind)
        raise APIError(f"{conflict_kind}_conflict", str(exc), http_status=409) from exc
    await session.commit()
    return AcceptedTask(task_id=task_id)
