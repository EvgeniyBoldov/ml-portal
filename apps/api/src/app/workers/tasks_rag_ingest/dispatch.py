"""Transactional-outbox dispatcher for RAG ingest pipelines."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from celery import Task
from sqlalchemy import and_, select

from app.celery_app import app as celery_app
from app.models.rag_ingest import RAGIngestRun, RAGIngestStageRun
from app.repositories.factory import AsyncRepositoryFactory
from app.services.rag_status_manager import RAGStatusManager
from app.workers.session_factory import get_worker_session
from app.workers.tasks_rag_ingest.delivery import LEGACY_MEMORY_STAGES, MAX_DELIVERIES, delivery_due


async def _dispatch(outbox_id: str) -> str | None:
    async with get_worker_session() as session:
        from app.models.rag import RAGDocument
        from app.models.rag_ingest import RAGIngestOutbox
        run_doc_id = await session.scalar(
            select(RAGIngestRun.doc_id)
            .join(RAGIngestOutbox, RAGIngestOutbox.run_id == RAGIngestRun.id)
            .where(RAGIngestOutbox.id == UUID(outbox_id))
        )
        if run_doc_id is None:
            return None
        document = await session.scalar(
            select(RAGDocument).where(RAGDocument.id == run_doc_id).with_for_update()
        )
        if document is None:
            return None
        result = await session.execute(
            select(RAGIngestOutbox, RAGIngestRun)
            .join(RAGIngestRun, RAGIngestRun.id == RAGIngestOutbox.run_id)
            .where(RAGIngestOutbox.id == UUID(outbox_id))
            .with_for_update(skip_locked=True)
        )
        row = result.first()
        if not row:
            return None
        outbox, run = row
        if outbox.status != "pending" or run.status in {"cancelled", "failed", "completed"}:
            return outbox.celery_task_id

        # A newer generation wins.  We never dispatch obsolete queued work.
        if int(document.ingest_generation or 0) != run.generation:
            outbox.status = "cancelled"
            run.status = "cancelled"
            await session.commit()
            return None

        payload = dict(outbox.payload or {})
        payload.setdefault("source_id", str(run.doc_id))
        from app.models.rag_ingest import RAGIngestStageOutbox
        if run.resume_stage in {"embed", "index"}:
            stage_keys = [f"{run.resume_stage}.{alias}" for alias in run.target_models]
        else:
            stage_keys = ["extract"]
        stage_commands = [
            RAGIngestStageOutbox(run_id=run.id, stage_key=stage_key, payload=payload, status="pending")
            for stage_key in stage_keys
        ]
        for command in stage_commands:
            session.add(command)
        now = datetime.now(timezone.utc)
        outbox.status = "dispatched"
        outbox.attempts = int(outbox.attempts or 0) + 1
        outbox.dispatched_at = now
        run.status = "running"
        run.started_at = run.started_at or now
        await session.commit()
        # This is deliberately after commit. A periodic reconciler covers a
        # broker outage between the commit and this best-effort publication.
        for command in stage_commands:
            dispatch_rag_ingest_stage_outbox.delay(str(command.id))
        return str(stage_commands[0].id)


@celery_app.task(queue="maintenance.default", bind=True, acks_late=True, reject_on_worker_lost=True)
def dispatch_rag_ingest_outbox(self: Task, outbox_id: str) -> str | None:
    return asyncio.run(_dispatch(outbox_id))


async def _dispatch_stage(outbox_id: str) -> str | None:
    from app.models.rag_ingest import RAGIngestStageOutbox
    async with get_worker_session() as session:
        from app.models.rag import RAGDocument
        run_doc_id = await session.scalar(
            select(RAGIngestRun.doc_id)
            .join(RAGIngestStageOutbox, RAGIngestStageOutbox.run_id == RAGIngestRun.id)
            .where(RAGIngestStageOutbox.id == UUID(outbox_id))
        )
        if run_doc_id is None:
            return None
        document = await session.scalar(
            select(RAGDocument).where(RAGDocument.id == run_doc_id).with_for_update()
        )
        if document is None:
            return None
        row = (await session.execute(
            select(RAGIngestStageOutbox, RAGIngestRun)
            .join(RAGIngestRun, RAGIngestRun.id == RAGIngestStageOutbox.run_id)
            .where(RAGIngestStageOutbox.id == UUID(outbox_id))
            .with_for_update(skip_locked=True)
        )).first()
        if not row:
            return None
        command, run = row
        now = datetime.now(timezone.utc)
        if command.status not in {"pending", "dispatched"} or (
            run.status not in {"queued", "running"} and not (command.stage_key in LEGACY_MEMORY_STAGES and run.status == "completed")
        ):
            return command.celery_task_id
        if command.available_at and command.available_at > now:
            return command.celery_task_id

        if int(document.ingest_generation or 0) != run.generation:
            command.status = "cancelled"
            run.status = "cancelled"
            await session.commit()
            return None

        stage_run = None
        if command.status == "dispatched":
            expired = (await session.execute(
                select(RAGIngestStageOutbox, RAGIngestStageRun)
                .outerjoin(RAGIngestStageRun, and_(RAGIngestStageRun.run_id == RAGIngestStageOutbox.run_id,
                    RAGIngestStageRun.stage_key == RAGIngestStageOutbox.stage_key))
                .where(RAGIngestStageOutbox.id == command.id, delivery_due(now)),
            )).first()
            if expired is None:
                return command.celery_task_id
            _, stage_run = expired

        node = None
        if command.stage_key not in LEGACY_MEMORY_STAGES:
            factory = AsyncRepositoryFactory(session, run.tenant_id)
            manager = RAGStatusManager(session, factory)
            node_type, node_key = manager._split_stage_name(command.stage_key)
            node = await manager.status_repo.get_node(run.doc_id, node_type, node_key)
            if command.status == "dispatched" and node is not None and node.status == "cancelled":
                # Older API versions could persist cancellation only in this projection.
                await manager._cancel_stage_commands(run.doc_id, run.generation, command.stage_key)
                await session.commit()
                return None

        if command.deliveries >= MAX_DELIVERIES:
            reason = "Ingest stage delivery attempts exhausted"
            if command.stage_key in LEGACY_MEMORY_STAGES:
                command.status = "failed"
                command.last_error = reason
            else:
                from app.workers.tasks_rag_ingest.stage_context import IngestStageContext
                context = IngestStageContext(
                    source_id=run.doc_id, tenant_id=run.tenant_id, stage_name=command.stage_key,
                    session=session, redis=None, settings=None, repo_factory=factory, event_publisher=None,
                    status_manager=manager, run_id=run.id, generation=run.generation,
                )
                await context.set_failed(reason)
            await session.commit()
            return None

        from app.workers.tasks_rag_ingest import (
            extract_document, normalize_document, chunk_document, embed_chunks_model, index_model,
        )
        payload = command.payload or {}
        stage = command.stage_key
        if stage == "extract":
            task_fn = extract_document
            task_args = [str(run.doc_id), str(run.tenant_id), str(run.id), run.generation]
        elif stage == "normalize":
            task_fn = normalize_document
            task_args = [payload, str(run.tenant_id), str(run.id), run.generation]
        elif stage == "chunk":
            task_fn = chunk_document
            task_args = [payload, str(run.tenant_id), str(run.id), run.generation]
        elif stage.startswith("embed."):
            task_fn = embed_chunks_model
            task_args = [payload, str(run.tenant_id), stage.split(".", 1)[1], str(run.id), run.generation]
        elif stage.startswith("index."):
            task_fn = index_model
            task_args = [payload, str(run.tenant_id), str(run.id), run.generation]
        elif stage in {"shadow", "hipporag"}:
            from app.workers.tasks_hipporag_document import index_hipporag_document
            task_fn = index_hipporag_document
            task_args = [[payload], str(run.tenant_id), None, str(run.id)]
        else:
            raise ValueError(f"Unsupported RAG ingest stage command: {stage}")
        # A duplicate delivery of the queued message can still win admission.
        # After a running attempt expires, only the replacement ID is valid.
        task_id = command.celery_task_id
        if not task_id or (stage_run is not None and stage_run.status == "processing"):
            task_id = str(uuid4())
        command.attempts = int(command.attempts or 0) + 1
        try:
            task_fn.apply_async(args=task_args, task_id=task_id)
        except Exception as exc:
            command.last_error = f"broker publish failed: {type(exc).__name__}: {exc}"[:500]
            command.available_at = datetime.now(timezone.utc) + timedelta(
                seconds=min(300, 2 ** min(int(command.attempts or 1), 8))
            )
            await session.commit()
            raise
        # The document lock keeps the worker from claiming the command
        # before the queued ID and stage projection are committed together.
        if node is not None:
            node.status = "queued"
            node.celery_task_id = task_id
            node.updated_at = datetime.now(timezone.utc)
            await session.flush()
        if stage_run is not None:
            stage_run.status = "queued"
            stage_run.celery_task_id = task_id
            stage_run.started_at = None
        command.status = "dispatched"
        command.deliveries += 1
        command.celery_task_id = task_id
        command.dispatched_at = datetime.now(timezone.utc)
        command.last_error = None
        await session.commit()
        return task_id


@celery_app.task(queue="maintenance.default", bind=True, acks_late=True, reject_on_worker_lost=True)
def dispatch_rag_ingest_stage_outbox(self: Task, outbox_id: str) -> str | None:
    return asyncio.run(_dispatch_stage(outbox_id))
