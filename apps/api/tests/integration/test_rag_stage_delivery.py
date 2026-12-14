"""Stage delivery and cancellation on a disposable, migrated PostgreSQL database."""
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models.rag import RAGDocument
from app.models.rag_ingest import RAGIngestRun, RAGIngestStageOutbox, RAGIngestStageRun, RAGStatus
from app.models.tenant import Tenants
from app.repositories.factory import AsyncRepositoryFactory
from app.services.rag_status_manager import RAGStatusManager
from app.workers.tasks_rag_ingest import dispatch, reconcile
from app.workers.tasks_rag_ingest.stage_context import IngestStageContext, StageAttemptSuperseded

pytestmark = pytest.mark.skipif(not os.getenv("RAG_INGEST_TEST_URL"), reason="requires disposable migrated PostgreSQL")


@pytest.mark.asyncio
async def test_redelivery_fences_old_attempts_and_cancels_only_one_model(monkeypatch):
    engine = create_async_engine(os.environ["RAG_INGEST_TEST_URL"])
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                async with AsyncSession(connection, expire_on_commit=False, join_transaction_mode="create_savepoint") as session:
                    @asynccontextmanager
                    async def scope():
                        yield session

                    monkeypatch.setattr(dispatch, "get_worker_session", scope)
                    monkeypatch.setattr(reconcile, "get_worker_session", scope)
                    publish = Mock()
                    monkeypatch.setattr("app.workers.tasks_rag_ingest.index_model.apply_async", publish)
                    tenant = Tenants(name=f"Delivery {uuid4()}")
                    session.add(tenant)
                    await session.flush()
                    doc = RAGDocument(tenant_id=tenant.id, user_id=uuid4(), filename="test.txt", title="Test", ingest_generation=1)
                    session.add(doc)
                    await session.flush()
                    aliases = ["queued", "expired", "healthy", "exhausted"]
                    run = RAGIngestRun(doc_id=doc.id, tenant_id=tenant.id, generation=1, trigger="test",
                                       status="running", resume_stage="index", target_models=aliases)
                    session.add(run)
                    await session.flush()
                    now = datetime.now(timezone.utc)
                    commands = {}
                    for alias, started_at, deliveries in (
                        ("queued", None, 1), ("expired", now - timedelta(hours=2), 1),
                        ("healthy", now - timedelta(minutes=1), 1), ("exhausted", None, 4),
                    ):
                        key = f"index.{alias}"
                        task_id = f"old-{alias}"
                        status = "queued" if started_at is None else "processing"
                        command = RAGIngestStageOutbox(run_id=run.id, stage_key=key, status="dispatched", deliveries=deliveries,
                            celery_task_id=task_id, available_at=now - timedelta(hours=2), dispatched_at=now - timedelta(hours=2),
                            payload={"source_id": str(doc.id), "model_alias": alias, "embeddings_key": "artifact"})
                        commands[alias] = command
                        session.add_all([command, RAGIngestStageRun(run_id=run.id, stage_key=key, status=status,
                            started_at=started_at, celery_task_id=task_id),
                            RAGStatus(doc_id=doc.id, node_type="index", node_key=alias, status=status, celery_task_id=task_id)])
                    await session.commit()
                    due = await reconcile._pending_stage_outbox_ids(100)
                    assert set(due) >= {str(commands[key].id) for key in ("queued", "expired", "exhausted")}
                    assert str(commands["healthy"].id) not in due

                    assert await dispatch._dispatch_stage(str(commands["queued"].id)) == "old-queued"
                    replacement_id = await dispatch._dispatch_stage(str(commands["expired"].id))
                    assert replacement_id != "old-expired"
                    assert commands["expired"].deliveries == 2
                    assert await dispatch._dispatch_stage(str(commands["exhausted"].id)) is None
                    assert commands["exhausted"].status == "failed"
                    assert run.status == "running"
                    assert publish.call_count == 2

                    factory = AsyncRepositoryFactory(session, tenant.id)
                    manager = RAGStatusManager(session, factory)

                    def attempt(task_id):
                        return IngestStageContext(source_id=doc.id, tenant_id=tenant.id, stage_name="index.expired",
                            session=session, redis=None, settings=None, repo_factory=factory, event_publisher=None,
                            status_manager=manager, celery_task_id=task_id, run_id=run.id, generation=1)

                    assert not await attempt("old-expired").admit_attempt()
                    current = attempt(replacement_id)
                    assert await current.admit_attempt()
                    assert not await attempt(replacement_id).admit_attempt()
                    await manager.stop_stage(doc.id, "index.expired")
                    await session.commit()
                    with pytest.raises(StageAttemptSuperseded):
                        await current.lock_current_attempt()
                    assert commands["expired"].status == "cancelled"
                    assert commands["healthy"].status == "dispatched"
                    assert run.status == "running"
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()
