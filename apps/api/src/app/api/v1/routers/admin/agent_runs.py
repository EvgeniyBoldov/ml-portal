"""Admin read model for persisted, per-agent runtime journals."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import db_session, require_admin
from app.core.security import UserCtx
from app.repositories.external_requests import external_run_ids, get_external_request, list_external_requests
from app.schemas.admin_external_requests import ExternalRequestDetail, ExternalRequestPage, ExternalRequestTimelineItem
from app.schemas.runtime_events import RuntimeJournalEventResponse
from app.services.runtime_event_journal_service import RuntimeEventJournalService
from app.models.agent import Agent
from app.models.durable_runtime import DurableRuntimeEvent
from app.models.runtime_observability import RuntimeExecutionEvent
from app.models.user import Users

router = APIRouter()


def _event(row: object) -> RuntimeJournalEventResponse:
    return RuntimeJournalEventResponse(
        id=getattr(row, "id"), run_id=getattr(row, "run_id"), sequence=getattr(row, "sequence"),
        event_type=getattr(row, "event_type"), occurred_at=getattr(row, "occurred_at"),
        entity_type=getattr(row, "entity_type"), entity_id=getattr(row, "entity_id"),
        parent_entity_type=getattr(row, "parent_entity_type"), parent_entity_id=getattr(row, "parent_entity_id"),
        caused_by_event_id=getattr(row, "caused_by_event_id"), duration_ms=getattr(row, "duration_ms"),
        payload=getattr(row, "payload") or {},
    )


@router.get("")
async def list_agent_runs(
    tenant_id: UUID | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    paged: bool = False,
    db: AsyncSession = Depends(db_session),
    _: UserCtx = Depends(require_admin),
):
    journal = RuntimeEventJournalService(db)
    rows = await journal.list_agent_executions(
        tenant_id=tenant_id, limit=limit, offset=offset,
    )
    slugs = {str((row.payload or {}).get("agent_slug") or "") for row in rows}
    agents = (await db.execute(select(Agent).where(Agent.slug.in_(slugs - {""})))).scalars().all() if slugs - {""} else []
    by_slug = {agent.slug: agent for agent in agents}
    user_ids = {row.user_id for row in rows if row.user_id}
    users = (await db.execute(select(Users).where(Users.id.in_(user_ids)))).scalars().all() if user_ids else []
    user_name_by_id = {user.id: user.full_name or user.login for user in users}
    execution_ids = [row.entity_id for row in rows if row.entity_id]
    external = await external_run_ids(db, {row.run_id for row in rows if row.origin == "chat"})
    related_events = (await db.execute(select(RuntimeExecutionEvent).where(
        RuntimeExecutionEvent.run_id.in_({row.run_id for row in rows}),
        RuntimeExecutionEvent.event_type.in_(["agent_end", "access_snapshot"]),
        or_(RuntimeExecutionEvent.entity_id.in_(execution_ids), RuntimeExecutionEvent.parent_entity_id.in_(execution_ids)),
    ).order_by(RuntimeExecutionEvent.sequence))).scalars().all() if rows else []
    events_by_execution: dict[tuple[UUID, str], list[RuntimeExecutionEvent]] = {}
    for event in related_events:
        owner_id = str(event.entity_id or "")
        if owner_id not in execution_ids:
            owner_id = str(event.parent_entity_id or "")
        if owner_id in execution_ids:
            events_by_execution.setdefault((event.run_id, owner_id), []).append(event)

    def owned_event(row: RuntimeExecutionEvent, event_type: str) -> RuntimeExecutionEvent | None:
        return next((event for event in reversed(events_by_execution.get((row.run_id, str(row.entity_id)), []))
                     if event.event_type == event_type), None)

    def terminal(row: RuntimeExecutionEvent) -> dict:
        event = owned_event(row, "agent_end")
        return (event.payload or {}) if event else {}

    def version(row: RuntimeExecutionEvent, key: str):
        event = owned_event(row, "access_snapshot")
        return (row.payload or {}).get(key) or ((event.payload or {}).get(key) if event else None)

    def duration_ms(row: RuntimeExecutionEvent) -> int | None:
        event = owned_event(row, "agent_end")
        return max(0, int((event.occurred_at - row.occurred_at).total_seconds() * 1000)) if event else None

    def task_title(row: RuntimeExecutionEvent) -> str | None:
        payload = row.payload or {}
        if row.origin == "shadow" and not payload.get("launch_source"):
            return None
        title = payload.get("task_title")
        return title if isinstance(title, str) else None

    items = [{
        "agent_execution_id": row.entity_id,
        "run_id": str(row.run_id),
        "tenant_id": str(row.tenant_id) if row.tenant_id else None,
        "user_id": str(row.user_id) if row.user_id else None,
        "agent_id": str(by_slug[slug].id) if (slug := str((row.payload or {}).get("agent_slug") or "")) in by_slug else None,
        "agent_name": by_slug[slug].name if slug in by_slug else None,
        "agent_slug": slug or None,
        "task_title": task_title(row),
        "status": terminal(row).get("status", "running"),
        "outcome": terminal(row).get("outcome"),
        "agent_type": (row.payload or {}).get("agent_type") or (by_slug[slug].agent_type if slug in by_slug else None),
        "launch_source": (row.payload or {}).get("launch_source") or ("a2a" if row.run_id in external else row.origin),
        "agent_version_id": version(row, "agent_version_id"),
        "agent_version": version(row, "agent_version"),
        "duration_ms": duration_ms(row),
        "user_name": user_name_by_id.get(row.user_id),
        "logging_level": row.logging_level,
        "started_at": row.occurred_at,
    } for row in rows]
    return {"items": items, "total": await journal.count_agent_executions(tenant_id)} if paged else items


@router.get("/external-requests", response_model=ExternalRequestPage)
async def list_external_assignment_runs(
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
    integration_id: UUID | None = None,
    task_id: str | None = Query(None, max_length=255),
    db: AsyncSession = Depends(db_session),
    _: UserCtx = Depends(require_admin),
) -> ExternalRequestPage:
    return await list_external_requests(db, limit=limit, offset=offset, integration_id=integration_id, task_id=task_id)


@router.get("/external-requests/{run_id}", response_model=ExternalRequestDetail)
async def get_external_assignment_run(
    run_id: UUID,
    db: AsyncSession = Depends(db_session),
    _: UserCtx = Depends(require_admin),
) -> ExternalRequestDetail:
    request = await get_external_request(db, run_id)
    if request is None:
        raise HTTPException(status_code=404, detail="External assignment not found")
    return request


def _response_trace_events(
    events: list[RuntimeExecutionEvent],
    step: ExternalRequestTimelineItem,
    timeline: list[ExternalRequestTimelineItem],
) -> list[RuntimeExecutionEvent]:
    """Read the foreground lifecycle for a durable reply from the existing journal."""
    foreground = [event for event in events if event.origin == "chat"]
    resumed_at = max(
        (item.resolved_at for item in timeline
         if item.occurred_at < step.occurred_at and item.resolved_at
         and item.resolved_at <= step.occurred_at),
        default=None,
    )
    start = next((
        event for event in reversed(foreground)
        if event.event_type == "run_start" and event.occurred_at <= step.occurred_at
        and (resumed_at is None or event.occurred_at >= resumed_at)
    ), None)
    if start is None:
        return []

    segment = []
    for event in foreground:
        if event.sequence < start.sequence:
            continue
        if event.sequence > start.sequence and event.event_type == "run_start":
            break
        segment.append(event)
        if event.event_type == "run_end":
            if event.payload.get("status") != step.kind:
                return []
            timer_pause_ids = {
                item.payload.get("pause_id") for item in segment
                if item.payload.get("stage") == "timer_paused"
            }
            if step.kind == "waiting_timer" and step.pause_id and timer_pause_ids:
                if str(step.pause_id) not in timer_pause_ids:
                    return []
            return segment
    if step.kind == "completed":
        marker = next((
            event for event in reversed(segment)
            if event.event_type == "final_answer_marker" and event.occurred_at <= step.occurred_at
        ), None)
        if marker is not None:
            return [event for event in segment if event.sequence <= marker.sequence]
    return []


@router.get("/external-requests/{run_id}/trace")
async def get_external_request_trace(
    run_id: UUID,
    event_id: UUID | None = None,
    db: AsyncSession = Depends(db_session),
    _: UserCtx = Depends(require_admin),
):
    if not await external_run_ids(db, {run_id}):
        raise HTTPException(status_code=404, detail="External assignment not found")
    events = await RuntimeEventJournalService(db).list_run_events(run_id)
    if event_id is not None:
        assignment = await get_external_request(db, run_id)
        if assignment is None:
            raise HTTPException(status_code=404, detail="External assignment not found")
        step = next((item for item in assignment.timeline if item.id == event_id), None)
        if step is None:
            raise HTTPException(status_code=404, detail="Assignment event not found")
        return {
            "run_id": str(run_id),
            "agent_execution_id": str(run_id),
            "external_request_id": str(run_id),
            "events": [_event(row) for row in _response_trace_events(list(events), step, assignment.timeline)],
        }
    serialized = [_event(row).model_dump(mode="json") for row in events]
    cancellation = await db.scalar(select(DurableRuntimeEvent).where(
        DurableRuntimeEvent.run_id == run_id,
        DurableRuntimeEvent.kind == "cancelled",
        DurableRuntimeEvent.payload["timer_pause_id"].astext.is_not(None),
    ).order_by(DurableRuntimeEvent.sequence.desc()).limit(1))
    if cancellation is not None:
        serialized.append(RuntimeJournalEventResponse(
            id=cancellation.id, run_id=run_id,
            sequence=max((row.sequence for row in events), default=0) + 1,
            event_type="status", occurred_at=cancellation.created_at,
            entity_type="run", entity_id=str(run_id),
            payload={"stage": "timer_cancelled", "pause_id": cancellation.payload["timer_pause_id"]},
        ).model_dump(mode="json"))
    return {
        "run_id": str(run_id),
        "agent_execution_id": str(run_id),
        "external_request_id": str(run_id),
        "events": serialized,
    }


@router.get("/{agent_execution_id}")
async def get_agent_run(
    agent_execution_id: UUID,
    db: AsyncSession = Depends(db_session),
    _: UserCtx = Depends(require_admin),
):
    events = await RuntimeEventJournalService(db).list_agent_execution_events(str(agent_execution_id))
    if not events:
        raise HTTPException(status_code=404, detail="Agent run not found")
    root = next((row for row in events if row.entity_type == "agent_execution"), events[0])
    slug = str((root.payload or {}).get("agent_slug") or "")
    agent = await db.scalar(select(Agent).where(Agent.slug == slug)) if slug else None
    payload = root.payload or {}
    request_id = payload.get("invocation_id") if payload.get("launch_source") == "a2a" else None
    if root.origin == "chat" and await external_run_ids(db, {root.run_id}):
        request_id = str(root.run_id)
    serialized = [_event(row).model_dump(mode="json") for row in events]
    if root.origin == "shadow":
        for event in serialized:
            if event["event_type"] == "agent_start" and not event["payload"].get("launch_source"):
                event["payload"].pop("task_title", None)
                event["payload"]["launch_source"] = "shadow"
    return {
        "agent_execution_id": str(agent_execution_id),
        "run_id": str(root.run_id),
        "agent_id": str(agent.id) if agent else None,
        "agent_name": agent.name if agent else None,
        "agent_slug": slug or None,
        "events": serialized,
        "external_request_id": request_id,
    }
