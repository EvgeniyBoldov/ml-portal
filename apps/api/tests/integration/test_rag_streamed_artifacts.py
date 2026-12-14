"""Run the JSONL pipeline against disposable PostgreSQL, Redis, S3 and Qdrant."""
import asyncio
import json
import os
from types import SimpleNamespace
from uuid import uuid4

from botocore.exceptions import ClientError
import pytest

from app.adapters.embeddings import EmbeddingServiceFactory
from app.adapters.impl.qdrant import QdrantVectorStore
from app.adapters.s3_client import s3_manager
from app.core.config import get_settings
from app.models.model_registry import Model, ModelStatus, ModelType
from app.models.rag import RAGDocument
from app.models.rag_ingest import RAGIndexPublication, Source
from app.models.tenant import Tenants
from app.repositories.factory import AsyncRepositoryFactory
from app.repositories.rag_ingest_repos import AsyncChunkRepository
from app.services.rag_index_publication import PUBLICATION_FIELD
from app.services.rag_storage_audit import audit_documents
from app.services.rag_status_manager import RAGStatusManager, StageStatus
from app.workers.session_factory import get_worker_session
from app.workers.tasks_rag_ingest import chunk_document, embed_chunks_model, index_model

pytestmark = pytest.mark.skipif(os.getenv("RAG_STREAMED_ARTIFACTS_TEST") != "1", reason="requires disposable stores")


def test_chunks_embeddings_and_index_are_written_in_batches(monkeypatch):
    settings = get_settings()
    doc_id, alias = uuid4(), f"batch-test-{uuid4().hex}"
    collection_name = None
    tenant_id = None
    total = 505
    first_page = {"kind": "page", "number": 1, "start": 0, "end": 5}
    fail_after_first_batch = False
    failed_attempt_calls = 0
    insert_sizes, embed_sizes, upsert_sizes = [], [], []
    put = QdrantVectorStore.upsert
    insert = AsyncChunkRepository.create_batch

    async def track_insert(self, chunks):
        insert_sizes.append(len(chunks))
        return await insert(self, chunks)

    async def track_upsert(self, name, vectors, payloads, ids):
        nonlocal collection_name, failed_attempt_calls
        collection_name = name
        upsert_sizes.append(len(vectors))
        if fail_after_first_batch:
            failed_attempt_calls += 1
            if failed_attempt_calls > 1:
                raise RuntimeError("second Qdrant batch interrupted")
        await put(self, name, vectors, payloads, ids)

    def embed(texts):
        embed_sizes.append(len(texts))
        return [[1.0, 0.5, 0.0] for _ in texts]

    adapter = SimpleNamespace(get_model_info=lambda: SimpleNamespace(dimensions=3, max_tokens=256, version="test-v1"),
                              embed_texts=embed)
    monkeypatch.setattr(EmbeddingServiceFactory, "get_service", lambda _: adapter)
    monkeypatch.setattr(AsyncChunkRepository, "create_batch", track_insert)
    monkeypatch.setattr(QdrantVectorStore, "upsert", track_upsert)

    async def seed():
        nonlocal tenant_id
        async with get_worker_session() as session:
            tenant = Tenants(name=f"Batches {uuid4()}")
            model = Model(alias=alias, name="Test encoder", type=ModelType.EMBEDDING, provider="local",
                          connector="local_emb_http", provider_model_name="synthetic", base_url="http://unused",
                          enabled=True, status=ModelStatus.AVAILABLE, embedding_dimensions=3,
                          max_input_tokens=256, model_version="test-v1")
            session.add_all([tenant, model])
            await session.flush()
            tenant_id = tenant.id
            session.add(RAGDocument(id=doc_id, tenant_id=tenant_id, user_id=uuid4(), filename="batch.txt", title="Batch test"))
            await session.flush()
            session.add(Source(source_id=doc_id, tenant_id=tenant_id, meta={"chunk_size": 1, "chunk_overlap": 0}))
            await session.flush()
            await RAGStatusManager(session, AsyncRepositoryFactory(session, tenant_id)).initialize_document_statuses(
                doc_id, tenant_id, [alias],
            )
            await session.commit()
        canonical_key = f"{tenant_id}/{doc_id}/canonical.json"
        try:
            s3_manager._get_client().head_bucket(Bucket=settings.S3_BUCKET_RAG)
        except ClientError:
            s3_manager._get_client().create_bucket(Bucket=settings.S3_BUCKET_RAG)
        assert await s3_manager.upload_content_sync(settings.S3_BUCKET_RAG, canonical_key,
            json.dumps({"text": " ".join(f"word{index}" for index in range(total)),
                        "locations": [first_page]}).encode())
        return canonical_key

    async def verify(result, expected_publication=None):
        store = QdrantVectorStore()
        try:
            async with get_worker_session() as session:
                active = await session.get(RAGIndexPublication, (doc_id, result["collection"]))
                assert active is not None
                if expected_publication is not None:
                    assert active.publication_id == expected_publication
                assert await store.count_by_filter(result["collection"], {
                    "source_id": str(doc_id), PUBLICATION_FIELD: str(active.publication_id),
                }) == total
                assert await store.count_by_filter(result["collection"], {"source_id": str(doc_id)}) == total
                assert await store.count_by_filter(result["collection"], {
                    "source_id": str(doc_id), PUBLICATION_FIELD: str(active.publication_id), "page": 1,
                }) == 1
                return active.publication_id
        finally:
            await (await store.get_client()).close()

    async def prepare_reindex(original_key):
        retry_key = original_key.removesuffix(".jsonl") + "-retry.jsonl"
        await asyncio.to_thread(
            s3_manager._get_client().copy_object, Bucket=settings.S3_BUCKET_RAG, Key=retry_key,
            CopySource={"Bucket": settings.S3_BUCKET_RAG, "Key": original_key},
        )
        async with get_worker_session() as session:
            manager = RAGStatusManager(session, AsyncRepositoryFactory(session, tenant_id))
            await manager.transition_stage(doc_id, f"index.{alias}", StageStatus.QUEUED)
            await session.commit()
        return retry_key

    async def cleanup():
        if collection_name:
            store = QdrantVectorStore()
            try:
                await store.delete_collection(collection_name)
            finally:
                await (await store.get_client()).close()
        if tenant_id is not None:
            async for obj in s3_manager.iter_objects(settings.S3_BUCKET_RAG, f"{tenant_id}/{doc_id}/"):
                await s3_manager.delete_object(settings.S3_BUCKET_RAG, obj["Key"])
            async with get_worker_session() as session:
                tenant = await session.get(Tenants, tenant_id)
                if tenant is not None:
                    await session.delete(tenant)
                    await session.commit()

    try:
        canonical_key = asyncio.run(seed())
        chunks = chunk_document.run({"source_id": str(doc_id), "canonical_key": canonical_key}, str(tenant_id))
        assert chunks["chunk_count"] == total
        embeddings = embed_chunks_model.run(chunks, str(tenant_id), alias)
        assert embeddings["count"] == total
        result = index_model.run(embeddings, str(tenant_id))
        assert result["indexed_count"] == total
        assert insert_sizes == [500, 5]
        assert sum(embed_sizes) == total and max(embed_sizes) <= 32
        assert upsert_sizes == [100] * 5 + [5]
        publication = asyncio.run(verify(result))
        report = asyncio.run(audit_documents([doc_id], include_hipporag=False))
        assert report["redis"] == "reachable"
        document_report, = report["documents"]
        assert document_report["s3_objects"] == [{"key": chunks["chunks_key"], "status": "present"}]
        index_report, = document_report["qdrant_publications"]
        assert index_report["status"] == "consistent"
        assert index_report["active_points"] == total

        retry_key = asyncio.run(prepare_reindex(embeddings["embeddings_key"]))
        fail_after_first_batch = True
        with pytest.raises(RuntimeError, match="second Qdrant batch interrupted"):
            index_model.run({**embeddings, "embeddings_key": retry_key}, str(tenant_id))
        assert failed_attempt_calls == 4
        asyncio.run(verify(result, expected_publication=publication))
    finally:
        asyncio.run(cleanup())
