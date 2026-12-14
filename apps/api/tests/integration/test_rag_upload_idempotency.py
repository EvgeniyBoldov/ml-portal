"""Concurrent upload reservations on disposable, migrated PostgreSQL."""
import asyncio
import os
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.exceptions import ConflictError, NotFoundError
from app.models.rag import RAGDocument
from app.models.tenant import Tenants
from app.services.rag_upload_idempotency import reserve_upload

pytestmark = pytest.mark.skipif(not os.getenv("RAG_INGEST_TEST_URL"), reason="requires disposable migrated PostgreSQL")


@pytest.mark.asyncio
async def test_concurrent_key_waits_for_upload_commit_and_only_replays_same_request():
    engine = create_async_engine(os.environ["RAG_INGEST_TEST_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    user_id = uuid4()
    try:
        async with sessions() as first, sessions() as second:
            tenant = Tenants(name=f"Upload {uuid4()}")
            first.add(tenant)
            await first.commit()
            scope = {"tenant_id": tenant.id, "user_id": user_id}
            request = {"digest": "a", "tags": ["report"]}
            winner = await reserve_upload(first, "same-key", request=request, **scope)
            assert winner.response is None
            pending = asyncio.create_task(reserve_upload(second, "same-key", request=request, **scope))
            try:
                done, _ = await asyncio.wait({pending}, timeout=0.1)
                assert not done
                document = RAGDocument(tenant_id=tenant.id, user_id=user_id, filename="report.txt", title="Report")
                first.add(document)
                await first.flush()
                winner.document_id = document.id
                winner.response = {"id": str(document.id)}
                await first.commit()
                replay = await asyncio.wait_for(pending, timeout=5)
                assert replay.response == winner.response
            finally:
                if not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)

            with pytest.raises(ConflictError):
                await reserve_upload(second, "same-key", request={"digest": "b"}, **scope)
            independent = await reserve_upload(second, "same-key", request=request, **{**scope, "user_id": uuid4()})
            different_destination = await reserve_upload(second, "same-key", request=request, collection_id=uuid4(), **scope)
            assert independent.response is different_destination.response is None
            await second.rollback()
            rolled_back = await reserve_upload(second, "retry-key", request=request, **scope)
            assert rolled_back.response is None
            await second.rollback()
            assert (await reserve_upload(second, "retry-key", request={"digest": "after-rollback"}, **scope)).response is None
            await second.rollback()
            await first.delete(document)
            await first.commit()
            with pytest.raises(NotFoundError):
                await reserve_upload(second, "same-key", request=request, **scope)
            await second.rollback()
            await first.delete(tenant)
            await first.commit()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("RAG_UPLOAD_S3_TEST"), reason="requires disposable MinIO")
async def test_upload_http_replay_preserves_one_original_and_returns_same_document(monkeypatch):
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI
    from sqlalchemy import select

    from app.adapters.s3_client import s3_manager
    from app.api.v1.routers.rag import upload
    from app.core.config import get_settings
    from app.repositories.factory import AsyncRepositoryFactory

    engine = create_async_engine(os.environ["RAG_INGEST_TEST_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    user_id = uuid4()
    bucket = get_settings().S3_BUCKET_RAG
    saved = []
    try:
        async with sessions() as session:
            tenant = Tenants(name=f"Upload HTTP {uuid4()}")
            session.add(tenant)
            await session.commit()
        tenant_id = tenant.id

        async def get_session():
            async with sessions() as session:
                yield session
                await session.commit()

        async def get_factory(session=upload.Depends(upload.db_uow)):
            return AsyncRepositoryFactory(session, tenant_id, user_id)

        app = FastAPI()
        app.include_router(upload.router)
        app.dependency_overrides[upload.db_uow] = get_session
        app.dependency_overrides[upload.get_current_user] = lambda: SimpleNamespace(id=user_id)
        app.dependency_overrides[upload.get_async_repository_factory] = get_factory
        monkeypatch.setattr(upload, "get_redis_client", lambda: None)

        body = b"hello world\n" * 100_000
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for key in ("same-upload", "same-upload", "new-upload"):
                result = await client.post("/upload", files={"file": ("report.txt", body, "text/plain")},
                                           headers={"Idempotency-Key": key})
                assert result.status_code == 200, result.text
                saved.append(result.json()["id"])
        assert saved[0] == saved[1] and saved[0] != saved[2]
        async with sessions() as session:
            rows = (await session.scalars(select(RAGDocument).where(RAGDocument.tenant_id == tenant_id))).all()
            assert len(rows) == 2
            originals = await s3_manager.list_objects(bucket, prefix=f"{tenant_id}/")
            assert {obj["Key"] for obj in originals} == {row.s3_key_raw for row in rows}
            for row in rows:
                assert await s3_manager.get_object(bucket, row.s3_key_raw) == body
                await s3_manager.delete_object(bucket, row.s3_key_raw)
            await session.delete(await session.get(Tenants, tenant_id))
            await session.commit()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_collection_receipt_uses_membership_for_shared_document():
    from app.models.collection import Collection
    from app.models.rag_ingest import DocumentCollectionMembership, Source
    from app.models.tool_instance import ToolInstance

    engine = create_async_engine(os.environ["RAG_INGEST_TEST_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as session:
            owner, consumer = (Tenants(name=f"Upload sharing {uuid4()}") for _ in range(2))
            instance = ToolInstance(slug=f"upload-sharing-{uuid4()}", name="Test", connector_type="data",
                                    connector_subtype="api", instance_kind="data", domain="api",
                                    placement="remote", url="http://unused", config={})
            session.add_all([owner, consumer, instance])
            await session.flush()
            doc = RAGDocument(tenant_id=owner.id, user_id=uuid4(), filename="report.txt", title="Report")
            collection = Collection(tenant_id=consumer.id, slug=f"upload-sharing-{uuid4()}", name="Shared",
                                    collection_type="document", data_instance_id=instance.id)
            session.add_all([doc, collection])
            await session.flush()
            session.add(Source(source_id=doc.id, tenant_id=owner.id))
            await session.flush()
            membership = DocumentCollectionMembership(tenant_id=owner.id, source_id=doc.id, collection_id=collection.id)
            session.add(membership)
            await session.flush()
            scope = {"tenant_id": consumer.id, "user_id": doc.user_id, "collection_id": collection.id}
            receipt = await reserve_upload(session, "shared", request={"digest": "a"}, **scope)
            receipt.document_id = doc.id
            receipt.response = {"id": str(doc.id)}
            await session.flush()
            assert (await reserve_upload(session, "shared", request={"digest": "a"}, **scope)).response == receipt.response
            await session.delete(membership)
            await session.flush()
            with pytest.raises(NotFoundError):
                await reserve_upload(session, "shared", request={"digest": "a"}, **scope)
            assert await session.get(RAGDocument, doc.id) is doc
    finally:
        await engine.dispose()
