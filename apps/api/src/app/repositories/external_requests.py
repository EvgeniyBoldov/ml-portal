from uuid import UUID

from sqlalchemy import case, func, literal, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.chat_turn import ChatTurn
from app.models.assignment_integration import AssignmentIntegration
from app.models.durable_runtime import (
    DurableRuntimeCommand,
    DurableRuntimeEvent,
    DurableRuntimePause,
    DurableRuntimeRun,
    DurableRuntimeSegment,
)
from app.models.user import Users
from app.models.shadow_invocation import ShadowInvocation
from app.models.runtime_observability import RuntimeExecutionEvent
from app.schemas.admin_external_requests import (
    ExternalRequestDetail,
    ExternalRequestListItem,
    ExternalRequestPage,
    ExternalRequestTimelineItem,
)

_run = DurableRuntimeRun
_a2a_source = _run.recipient["a2a"]["source"]
_assignment_source = _run.recipient["assignment"]["source"]
_source_type = func.coalesce(_a2a_source["type"].astext, _assignment_source["type"].astext)
_source_id = func.coalesce(_a2a_source["id"].astext, _assignment_source["id"].astext)
_a2a = _run.recipient["a2a"]
_a2a_task = _a2a["task_id"].astext
_external = or_(_a2a_task.is_not(None), _source_type.is_not(None) & _source_id.is_not(None))
_wake_at = select(DurableRuntimePause.wake_at).where(
    DurableRuntimePause.run_id == _run.id,
    DurableRuntimePause.status == "active",
    DurableRuntimePause.kind == "waiting_timer",
).scalar_subquery()
_shadow = ShadowInvocation
_user_name = func.coalesce(func.nullif(Users.full_name, ""), Users.login)
_integration_id = select(AssignmentIntegration.id).where(
    AssignmentIntegration.runtime_user_id == Users.id,
).scalar_subquery()
_integration_name = select(AssignmentIntegration.name).where(
    AssignmentIntegration.runtime_user_id == Users.id,
).limit(1).scalar_subquery()
_direct_source = case(
    (Users.auth_provider == "integration", func.coalesce(_integration_name, Users.login)), else_="A2A",
)
_direct_columns = (
    _shadow.id.label("run_id"), _direct_source.label("source"), _shadow.status,
    _user_name.label("user_name"), _shadow.created_at, _shadow.updated_at,
    _shadow.a2a_context["task_id"].astext.label("task_id"),
    _shadow.a2a_context["conversation_id"].astext.label("conversation_id"),
    _shadow.a2a_context["user"].label("initiator"),
    _integration_id.label("integration_id"),
    literal("agent").label("route"), literal(None).label("wake_at"),
    _shadow.agent.label("agent_slug"),
    select(Agent.name).where(Agent.slug == _shadow.agent).scalar_subquery().label("agent_name"),
)
_request_text = func.coalesce(_run.request_payload["content"].astext, "")
_summary_columns = (
    _run.id.label("run_id"),
    func.coalesce(_source_type + literal(":") + _source_id, _integration_name, _run.recipient["integration_id"].astext, "A2A").label("source"),
    _run.status,
    func.coalesce(func.nullif(Users.full_name, ""), Users.login).label("user_name"),
    _run.created_at,
    _run.updated_at,
    _a2a_task.label("task_id"),
    _a2a["conversation_id"].astext.label("conversation_id"),
    _a2a["user"].label("initiator"),
    _integration_id.label("integration_id"),
    literal("planner").label("route"),
    _wake_at.label("wake_at"),
    literal(None).label("agent_slug"),
    literal(None).label("agent_name"),
)


async def external_run_ids(session: AsyncSession, run_ids: set[UUID]) -> set[UUID]:
    if not run_ids:
        return set()
    return set(await session.scalars(select(_run.id).where(_run.id.in_(run_ids), _external)))


async def list_external_requests(
    session: AsyncSession, *, limit: int, offset: int,
    integration_id: UUID | None = None, task_id: str | None = None,
) -> ExternalRequestPage:
    requests = union_all(
        select(*_summary_columns, func.substr(_request_text, 1, 181).label("text_preview"))
        .join(Users, Users.id == _run.owner_user_id).where(_external),
        select(*_direct_columns, literal("Структурированное поручение").label("text_preview"))
        .join(Users, Users.id == _shadow.user_id).where(_shadow.a2a_key.is_not(None)),
    ).subquery()
    filters = []
    if integration_id is not None:
        filters.append(requests.c.integration_id == integration_id)
    if task_id:
        filters.append(requests.c.task_id == task_id)
    total = await session.scalar(select(func.count()).select_from(requests).where(*filters))
    statement = select(requests).where(*filters).order_by(requests.c.created_at.desc(), requests.c.run_id.desc()).offset(offset).limit(limit)
    rows = (await session.execute(statement)).mappings()
    return ExternalRequestPage(items=[ExternalRequestListItem.model_validate(row) for row in rows], total=total or 0)


async def get_external_request(session: AsyncSession, run_id: UUID) -> ExternalRequestDetail | None:
    statement = (
        select(*_summary_columns, _request_text.label("text"), ChatTurn.completed_at, _run.recipient)
        .join(Users, Users.id == _run.owner_user_id)
        .join(ChatTurn, ChatTurn.id == _run.chat_turn_id)
        .where(_run.id == run_id, _external)
    )
    row = (await session.execute(statement)).mappings().one_or_none()
    if row is not None:
        a2a = (row["recipient"] or {}).get("a2a")
        response_mode = ("callback" if a2a.get("reply_to") else "polling") if a2a else None
        return ExternalRequestDetail(
            **row, response_mode=response_mode, timeline=await _load_timeline(session, run_id),
            agent_execution_ids=await _execution_ids(session, RuntimeExecutionEvent.run_id == run_id),
        )

    direct = (await session.execute(
        select(*_direct_columns, _shadow.data, _shadow.result, _shadow.error)
        .join(Users, Users.id == _shadow.user_id)
        .where(_shadow.id == run_id, _shadow.a2a_key.is_not(None))
    )).mappings().one_or_none()
    if direct is None:
        return None
    completed_at = direct["updated_at"] if direct["status"] in {"completed", "failed"} else None
    timeline = [ExternalRequestTimelineItem(id=run_id, kind="accepted", occurred_at=direct["created_at"])]
    if completed_at:
        timeline.append(ExternalRequestTimelineItem(
            id=run_id, kind=direct["status"], occurred_at=completed_at, text=direct["error"],
        ))
    return ExternalRequestDetail(
        **direct, text="", completed_at=completed_at, timeline=timeline, response_mode="polling",
        agent_execution_ids=await _execution_ids(
            session, or_(
                # Newer journals key the run by the invocation id.
                RuntimeExecutionEvent.run_id == run_id,
                # Legacy journals used a random run id and linked only through
                # the agent_start payload.
                RuntimeExecutionEvent.payload["invocation_id"].astext == str(run_id),
            ),
        ),
    )


async def _execution_ids(session: AsyncSession, condition) -> list[str]:
    rows = await session.scalars(select(RuntimeExecutionEvent.entity_id).where(
        condition, RuntimeExecutionEvent.event_type == "agent_start",
        RuntimeExecutionEvent.entity_type == "agent_execution",
        RuntimeExecutionEvent.entity_id.is_not(None),
    ).order_by(RuntimeExecutionEvent.occurred_at))
    return list(dict.fromkeys(rows))


async def _load_timeline(session: AsyncSession, run_id: UUID) -> list[ExternalRequestTimelineItem]:
    events = await session.scalars(
        select(DurableRuntimeEvent)
        .where(DurableRuntimeEvent.run_id == run_id)
        .order_by(DurableRuntimeEvent.sequence)
    )
    pauses = await session.scalars(
        select(DurableRuntimePause)
        .where(DurableRuntimePause.run_id == run_id)
        .order_by(DurableRuntimePause.created_at, DurableRuntimePause.id)
    )
    answers = await session.scalars(
        select(DurableRuntimeCommand)
        .where(DurableRuntimeCommand.run_id == run_id, DurableRuntimeCommand.kind == "answer")
        .order_by(DurableRuntimeCommand.created_at, DurableRuntimeCommand.id)
    )
    timer_resumes = await session.scalars(
        select(DurableRuntimeSegment)
        .where(DurableRuntimeSegment.run_id == run_id, DurableRuntimeSegment.reason == "timer_elapsed")
        .order_by(DurableRuntimeSegment.sequence)
    )

    silent_pauses = {str(pause.id): pause for pause in pauses}
    timeline = []
    for event in events:
        pause = silent_pauses.pop(str(event.payload.get("pause_id")), None)
        text = event.payload.get("content") or event.payload.get("text") or event.payload.get("error")
        a2a = (event.recipient or {}).get("a2a")
        has_delivery = not a2a or (
            a2a.get("reply_to") and event.kind in {"completed", "failed", "cancelled"}
        )
        timeline.append(ExternalRequestTimelineItem(
            id=event.id,
            kind=event.kind,
            pause_id=pause.id if pause else None,
            occurred_at=event.created_at,
            text=text if isinstance(text, str) else None,
            wake_at=pause.wake_at if pause else None,
            resolved_at=pause.resolved_at if pause else None,
            delivery_status=event.status if has_delivery else None,
            delivered_at=event.delivered_at,
            delivery_attempts=event.attempts,
        ))

    timeline.extend(ExternalRequestTimelineItem(
        id=pause.id,
        kind=pause.kind,
        pause_id=pause.id,
        text=_pause_message(pause),
        occurred_at=pause.created_at,
        wake_at=pause.wake_at,
        resolved_at=pause.resolved_at,
    ) for pause in silent_pauses.values())
    timeline.extend(ExternalRequestTimelineItem(
        id=answer.id,
        kind="answer",
        occurred_at=answer.created_at,
        answer=answer.payload.get("response"),
    ) for answer in answers)
    timeline.extend(ExternalRequestTimelineItem(
        id=segment.id,
        kind="timer_elapsed",
        occurred_at=segment.created_at,
    ) for segment in timer_resumes)
    return sorted(timeline, key=lambda item: item.occurred_at)


def _pause_message(pause: DurableRuntimePause) -> str | None:
    context = pause.payload.get("context") or {}
    interaction = context.get("interaction") or {}
    text = context.get("user_update") if pause.kind == "waiting_timer" else interaction.get("question")
    return text if isinstance(text, str) else None
