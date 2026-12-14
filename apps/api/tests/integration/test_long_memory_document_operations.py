"""Exercise migration, generation fencing and durable deletion on disposable PostgreSQL."""
import importlib
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import ForeignKeyConstraint, MetaData, text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.models.rag import RAGDocument
from app.models.rag_ingest import RAGStatus, Source
from app.services.long_memory_document_service import LongMemoryDocumentService, document_memory_nodes
from app.models.long_memory_document import LongMemoryDocumentOperation
from app.repositories.long_memory_document_repository import LongMemoryDocumentRepository


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv('MEMORY_OPERATIONS_TEST_URL'), reason='Disposable PostgreSQL is required')
async def test_document_operations_survive_source_deletion_and_fence_old_progress():
    engine = create_async_engine(os.environ['MEMORY_OPERATIONS_TEST_URL'])
    schema = 'memory_ops_' + uuid4().hex
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(f'CREATE SCHEMA {schema}')
            await connection.exec_driver_sql(f'SET LOCAL search_path TO {schema},public')
            await connection.exec_driver_sql("CREATE TYPE documentstatus AS ENUM ('uploaded','uploading','processing','processed','ready','failed','archived','queued')")
            metadata = MetaData()
            for model in (RAGDocument, RAGStatus, Source):
                table = model.__table__.to_metadata(metadata)
                for constraint in list(table.constraints):
                    if isinstance(constraint, ForeignKeyConstraint):
                        table.constraints.remove(constraint)
                if model is RAGDocument:
                    table._columns.remove(table.c.long_memory_generation)
                await connection.run_sync(lambda sync, table=table: table.create(sync))
            migration = importlib.import_module('app.migrations.versions.0192_long_memory_document_operations')
            def upgrade(sync):
                original = migration.op
                migration.op = Operations(MigrationContext.configure(sync))
                try:
                    migration.upgrade()
                finally:
                    migration.op = original
            await connection.run_sync(upgrade)
        scoped = create_async_engine(os.environ['MEMORY_OPERATIONS_TEST_URL'], connect_args={'server_settings': {'search_path': schema + ',public'}})
        try:
            sessions = async_sessionmaker(scoped, expire_on_commit=False)
            async with sessions() as session:
                doc = RAGDocument(id=uuid4(), tenant_id=uuid4(), user_id=uuid4(), filename='doc.txt', title='Document', s3_key_processed='canonical.json')
                session.add(doc)
                session.add(Source(source_id=doc.id, tenant_id=doc.tenant_id, meta={}))
                await session.commit()
                service = LongMemoryDocumentService(session)
                added = await service.enqueue(doc.id, 'add')
                await session.commit()
                self_same = await service.enqueue(doc.id, 'add')
                assert self_same.id == added.id
                deleted = await service.enqueue(doc.id, 'delete')
                await session.commit()
                assert deleted.generation == added.generation + 1
                await service.project(added, {'steps': {'index': {'status': 'completed', 'metrics': {'facts': 999}}}})
                await session.commit()
                nodes = await document_memory_nodes(session, doc.id)
                assert all(node['status'] == 'queued' and node['metrics']['action'] == 'delete' for node in nodes)
                await session.execute(text('DELETE FROM sources WHERE source_id=:id'), {'id': doc.id})
                await session.execute(text('DELETE FROM ragdocuments WHERE id=:id'), {'id': doc.id})
                await session.commit()
                assert (await service.repository.latest(doc.id)).id == deleted.id
        finally:
            await scoped.dispose()
    finally:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS {schema} CASCADE')
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv('MEMORY_OPERATIONS_TEST_URL'), reason='Disposable PostgreSQL is required')
async def test_recovery_respects_permanent_failures_cooldown_provider_delay_and_attempt_limit():
    url = os.environ['MEMORY_OPERATIONS_TEST_URL']
    schema = 'memory_retry_' + uuid4().hex
    engine = create_async_engine(url)
    scoped = create_async_engine(url, connect_args={'server_settings': {'search_path': schema + ',public'}})
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(f'CREATE SCHEMA {schema}')
        async with scoped.begin() as connection:
            await connection.run_sync(LongMemoryDocumentOperation.__table__.create)
        async with async_sessionmaker(scoped, expire_on_commit=False)() as session:
            from app.core.config import get_settings
            settings = get_settings()
            now = datetime.now(timezone.utc)
            old = now - timedelta(seconds=settings.HIPPO_OPERATION_RETRY_DELAY_SECONDS + 60)
            def operation(status='failed', progress=None, attempts=1, updated_at=old):
                row = LongMemoryDocumentOperation(id=uuid4(), document_id=uuid4(), tenant_id=uuid4(),
                    generation=1, action='add', status=status, attempts=attempts,
                    progress=progress or {}, payload={}, updated_at=updated_at)
                session.add(row)
                return row
            transient = operation(progress={'retryable': True, 'next_retry_at': old.isoformat()})
            legacy = operation()
            pending = operation(status='pending', attempts=0, updated_at=now)
            operation(progress={'retryable': False})
            operation(progress={'retryable': True}, updated_at=now)
            operation(progress={'retryable': True, 'next_retry_at': (now + timedelta(minutes=10)).isoformat()})
            operation(attempts=settings.HIPPO_OPERATION_MAX_ATTEMPTS)
            await session.commit()
            assert set(await LongMemoryDocumentRepository(session).recoverable()) == {transient.id, legacy.id, pending.id}
    finally:
        await scoped.dispose()
        async with engine.begin() as connection:
            await connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS {schema} CASCADE')
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv('MEMORY_OPERATIONS_TEST_URL'), reason='Disposable migrated PostgreSQL is required')
async def test_encoder_queue_preserves_active_model_until_selection_is_published():
    from sqlalchemy import select

    from app.core.exceptions import ConflictError
    from app.models.model_registry import Model, ModelStatus, ModelType
    from app.repositories.long_memory_config_repository import LongMemoryConfigRepository

    engine = create_async_engine(os.environ['MEMORY_OPERATIONS_TEST_URL'])
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            old, candidate = [Model(alias=f'test-{uuid4()}', name='Test encoder', type=ModelType.EMBEDDING,
                                    provider='local', connector='local_emb_http', provider_model_name='encoder',
                                    enabled=True, status=ModelStatus.AVAILABLE) for _ in range(2)]
            session.add_all([old, candidate])
            await session.flush()
            repository = LongMemoryConfigRepository(session)
            await repository.select_encoder(old.id)
            await repository.request_reindex(candidate.id)
            first = await repository.latest_rebuild()
            await repository.request_reindex(candidate.id)
            assert await repository.latest_rebuild() == first
            assert first['alias'] == candidate.alias and first['status'] == 'pending'
            assert await session.scalar(select(Model.id).where(Model.use_for_long_memory)) == old.id
            with pytest.raises(ConflictError):
                await repository.protect_encoder(candidate.id)
            await repository.select_encoder(candidate.id)
            assert await session.scalar(select(Model.id).where(Model.use_for_long_memory)) == candidate.id
    finally:
        await engine.dispose()
