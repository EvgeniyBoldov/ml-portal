"""Inspect persisted state for explicitly selected RAG documents."""
from __future__ import annotations

import argparse
import asyncio
import json
from contextlib import AsyncExitStack
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import func, select, text

from app.adapters.impl.qdrant import QdrantVectorStore
from app.adapters.s3_client import get_s3_client
from app.core.config import get_settings
from app.core.db import get_session_factory
from app.models.long_memory_document import LongMemoryDocumentOperation
from app.models.rag import RAGDocument
from app.models.rag_ingest import Chunk, DocumentCollectionMembership, RAGIndexPublication, RAGIndexRetirement, Source
from app.services.document_artifacts import normalize_document_source_meta
from app.services.hipporag_service import HippoRAGService
from app.services.rag_index_publication import PUBLICATION_FIELD


async def _index_report(store, collection, document_id, publication_id, expected_points):
    result = {"collection": collection, "publication_id": str(publication_id), "expected_points": expected_points}
    try:
        if not await store.collection_exists(collection):
            return {**result, "status": "missing_collection"}
        source_filter = {"source_id": str(document_id)}
        active = await store.count_by_filter(collection, {**source_filter, PUBLICATION_FIELD: str(publication_id)})
        total = await store.count_by_filter(collection, source_filter)
    except Exception as exc:
        return {**result, "status": "unavailable", "error_type": type(exc).__name__}
    status = "present" if active and expected_points is None else "consistent"
    if not active or (expected_points is not None and expected_points != active):
        status = "point_count_mismatch"
    return {**result, "status": status, "active_points": active, "total_document_points": total}


async def _object_report(store, bucket, keys):
    results = []
    for key in keys:
        try:
            found = await store.probe_object(bucket, key)
            results.append({"key": key, "status": "present" if found else "missing"})
        except Exception as exc:
            results.append({"key": key, "status": "unavailable", "error_type": type(exc).__name__})
    return results


async def audit_documents(document_ids: list[UUID], *, include_hipporag: bool) -> dict:
    settings = get_settings()
    s3 = get_s3_client()
    qdrant = QdrantVectorStore()
    async with Redis.from_url(settings.REDIS_URL, socket_connect_timeout=3, socket_timeout=3) as redis:
        try:
            redis_status = "reachable" if await redis.ping() else "unavailable"
        except Exception:
            redis_status = "unavailable"

    reports = []
    async with AsyncExitStack() as stack:
        stack.push_async_callback((await qdrant.get_client()).close)
        session = await stack.enter_async_context(get_session_factory()())
        hippo = HippoRAGService(session) if include_hipporag else None
        for document_id in dict.fromkeys(document_ids):
            async with session.begin():
                await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                document = await session.get(RAGDocument, document_id)
                source = await session.get(Source, document_id)
                artifacts = normalize_document_source_meta(source.meta if source else None)["artifacts"]
                keys = {artifact["key"] for artifact in artifacts.values() if artifact.get("key")}
                chunk_count = await session.scalar(select(func.count()).select_from(Chunk).where(
                    Chunk.source_id == document_id))
                memberships = await session.scalars(select(DocumentCollectionMembership.collection_id).where(
                    DocumentCollectionMembership.source_id == document_id))
                publications = await session.scalars(select(RAGIndexPublication).where(
                    RAGIndexPublication.document_id == document_id).order_by(RAGIndexPublication.collection_name))
                retirements = await session.scalars(select(RAGIndexRetirement).where(
                    RAGIndexRetirement.document_id == document_id).order_by(RAGIndexRetirement.available_at))
                operation = await session.scalar(select(LongMemoryDocumentOperation).where(
                    LongMemoryDocumentOperation.document_id == document_id
                ).order_by(LongMemoryDocumentOperation.generation.desc()).limit(1))
                if document:
                    keys.update(key for key in (document.s3_key_raw, document.s3_key_processed) if key)
                current_chunks = artifacts["chunks"].get("key")
                active_indexes = []
                for publication in publications:
                    expected = None
                    if publication.chunks_key:
                        keys.add(publication.chunks_key)
                        if publication.chunks_key == current_chunks:
                            expected = chunk_count
                    active_indexes.append((publication.collection_name, publication.publication_id, expected))
                report = {
                    "document_id": str(document_id),
                    "document_status": document.status if document else None,
                    "source_present": source is not None,
                    "collection_ids": sorted(str(collection) for collection in memberships),
                    "current_chunk_count": chunk_count,
                    "pending_retirements": [
                        {"collection": row.collection_name,
                         "publication_id": str(row.publication_id) if row.publication_id else None,
                         "due_at": row.available_at.isoformat(), "attempts": row.attempts}
                        for row in retirements
                    ],
                    "long_memory_operation": {"action": operation.action, "status": operation.status,
                                              "generation": operation.generation} if operation else None,
                }

            report["s3_objects"] = await _object_report(s3, settings.S3_BUCKET_RAG, sorted(keys))
            report["qdrant_publications"] = [
                await _index_report(qdrant, collection, document_id, publication_id, expected_points)
                for collection, publication_id, expected_points in active_indexes
            ]
            if hippo is not None:
                try:
                    info = await hippo.document_info(document_id)
                    report["hipporag"] = {"availability": info.get("availability", "unknown"),
                                          "scopes": info.get("scope_slugs", []), "indexes": info.get("indexes", {})}
                except Exception as exc:
                    report["hipporag"] = {"availability": "unavailable", "error_type": type(exc).__name__}
            reports.append(report)
    return {"redis": redis_status, "documents": reports}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("document_id", type=UUID, nargs="+")
    parser.add_argument("--hipporag", action="store_true", help="Include SQLite/volume state via the worker API")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(audit_documents(args.document_id, include_hipporag=args.hipporag)), indent=2))


if __name__ == "__main__":
    main()
