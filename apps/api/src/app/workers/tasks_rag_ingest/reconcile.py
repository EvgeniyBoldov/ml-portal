"""Recovery loop for transactional ingest commands and lost stage deliveries."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from celery import Task
from sqlalchemy import and_, or_, select

from app.celery_app import app as celery_app
from app.models.rag_ingest import RAGIngestOutbox, RAGIngestRun, RAGIngestStageOutbox, RAGIngestStageRun
from app.workers.tasks_rag_ingest.delivery import LEGACY_MEMORY_STAGES, delivery_due
from app.workers.session_factory import get_worker_session


async def _pending_outbox_ids(limit: int) -> list[str]:
    async with get_worker_session() as session:
        rows = await session.execute(
            select(RAGIngestOutbox.id)
            .where(
                RAGIngestOutbox.status == "pending",
                RAGIngestOutbox.available_at <= datetime.now(timezone.utc),
            )
            .order_by(RAGIngestOutbox.created_at)
            .limit(limit)
        )
        return [str(item) for item in rows.scalars().all()]


async def _pending_stage_outbox_ids(limit: int) -> list[str]:
    now = datetime.now(timezone.utc)
    async with get_worker_session() as session:
        rows = await session.execute(
            select(RAGIngestStageOutbox.id)
            .join(RAGIngestRun, RAGIngestRun.id == RAGIngestStageOutbox.run_id)
            .outerjoin(RAGIngestStageRun, and_(
                RAGIngestStageRun.run_id == RAGIngestStageOutbox.run_id,
                RAGIngestStageRun.stage_key == RAGIngestStageOutbox.stage_key,
            ))
            .where(or_(RAGIngestRun.status.in_(("queued", "running")), and_(
                RAGIngestStageOutbox.stage_key.in_(LEGACY_MEMORY_STAGES), RAGIngestRun.status == "completed",
            )))
            .where(or_(and_(RAGIngestStageOutbox.status == "pending", RAGIngestStageOutbox.available_at <= now),
                       delivery_due(now)))
            .order_by(RAGIngestStageOutbox.available_at, RAGIngestStageOutbox.id)
            .limit(limit)
        )
        return [str(item) for item in rows.scalars().all()]


@celery_app.task(queue="maintenance.default", bind=True)
def reconcile_rag_ingest_outbox(self: Task, limit: int = 100) -> int:
    from app.workers.tasks_rag_ingest.dispatch import (
        dispatch_rag_ingest_outbox, dispatch_rag_ingest_stage_outbox,
    )
    ids = asyncio.run(_pending_outbox_ids(limit))
    for outbox_id in ids:
        dispatch_rag_ingest_outbox.delay(outbox_id)
    stage_ids = asyncio.run(_pending_stage_outbox_ids(limit))
    for outbox_id in stage_ids:
        dispatch_rag_ingest_stage_outbox.delay(outbox_id)
    return len(ids) + len(stage_ids)
