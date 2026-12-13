"""
Collections document endpoints: upload, list, delete.
"""
from __future__ import annotations

import json
import uuid
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, UploadFile, File, Depends, Form, Query
from sqlalchemy import String, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import db_session, db_uow, get_current_user, get_redis_client
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.security import UserCtx
from app.models.collection import Collection
from app.repositories.factory import AsyncRepositoryFactory
from app.services.collection_service import CollectionService
from app.services.collection_document_ingest_service import CollectionDocumentUploadService
from app.services.document_artifacts import normalize_document_source_meta
from app.services.memory_scope_catalog import resolve_memory_scopes
from app.services.rag_ingest_service import RAGIngestService
from app.services.rag_status_manager import RAGStatusManager
from app.services.status_aggregator import calculate_aggregate_status
from app.adapters.s3_client import s3_manager

from .upload_shared import _resolve_collection, _require_collection_editor
from .stream_shared import _resolve_document_membership, _stop_pipeline_and_revoke
from app.api.v1.routers.rag.content_access import require_document_content_access

logger = get_logger(__name__)

router = APIRouter()


from app.schemas.long_memory_document import LongMemoryDocumentInspection, LongMemoryDocumentReceipt
from app.services.long_memory_document_service import LongMemoryDocumentService


async def _memory_document(collection_id: uuid.UUID, doc_id: uuid.UUID, session: AsyncSession, user: UserCtx) -> Collection:
    collection = await _resolve_collection(collection_id, session, user)
    membership = await _resolve_document_membership(session, collection.tenant_id, collection_id, doc_id)
    if not membership.in_collection:
        raise HTTPException(404, "Document not found in collection")
    return collection


@router.get("/{collection_id}/docs/{doc_id}/memory", response_model=LongMemoryDocumentInspection)
async def inspect_document_memory(collection_id: uuid.UUID, doc_id: uuid.UUID,
    session: AsyncSession = Depends(db_session), user: UserCtx = Depends(get_current_user)) -> dict[str, Any]:
    await _memory_document(collection_id, doc_id, session, user)
    result = await LongMemoryDocumentService(session).inspection(doc_id)
    from app.services.hipporag_service import HippoRAGService
    try:
        result["worker"] = await HippoRAGService(session).document_info(doc_id)
    except Exception:
        result["worker"] = {"availability": "unknown", "error": "LongMemory worker is unavailable"}
    return result


async def _queue_document_memory(collection_id: uuid.UUID, doc_id: uuid.UUID, action: Literal["add", "delete"],
                                 session: AsyncSession, user: UserCtx) -> dict[str, str]:
    collection = await _memory_document(collection_id, doc_id, session, user)
    await _require_collection_editor(session, user, collection)
    await require_document_content_access(
        session,
        user,
        document_id=doc_id,
        tenant_id=collection.tenant_id,
    )
    try:
        operation = await LongMemoryDocumentService(session).enqueue(doc_id, action)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    await session.commit()
    from app.workers.tasks_long_memory_documents import execute_long_memory_document
    try:
        execute_long_memory_document.delay(str(operation.id))
    except Exception:
        logger.warning("LongMemory dispatch deferred to recovery operation=%s", operation.id, exc_info=True)
    return {"document_id": str(doc_id), "operation_id": str(operation.id), "status": "queued" if operation.status == "pending" else operation.status}


@router.post("/{collection_id}/docs/{doc_id}/memory", status_code=202, response_model=LongMemoryDocumentReceipt)
async def add_document_memory(collection_id: uuid.UUID, doc_id: uuid.UUID,
    session: AsyncSession = Depends(db_session), user: UserCtx = Depends(get_current_user)) -> dict[str, Any]:
    """Add a document with canonical text to LongMemory."""
    return await _queue_document_memory(collection_id, doc_id, "add", session, user)


@router.post("/{collection_id}/docs/{doc_id}/memory/legacy-extract", status_code=410, deprecated=True)
async def add_document_memory_legacy(collection_id: uuid.UUID, doc_id: uuid.UUID,
    session: AsyncSession = Depends(db_session), user: UserCtx = Depends(get_current_user)) -> dict[str, Any]:
    """DEPRECATED: the legacy extraction route has been retired."""
    raise HTTPException(status_code=410, detail="Legacy LongMemory extraction is deprecated")


@router.delete("/{collection_id}/docs/{doc_id}/memory", status_code=202, response_model=LongMemoryDocumentReceipt)
async def remove_document_memory(collection_id: uuid.UUID, doc_id: uuid.UUID,
    session: AsyncSession = Depends(db_session), user: UserCtx = Depends(get_current_user)) -> dict[str, Any]:
    return await _queue_document_memory(collection_id, doc_id, "delete", session, user)


async def _cleanup_document_vectors(collection, session: AsyncSession, doc_id: uuid.UUID) -> None:
    if not collection.qdrant_collection_name:
        return
    try:
        from app.adapters.impl.qdrant import QdrantVectorStore
        from app.services.collection.vector_lifecycle import (
            CollectionVectorLifecycleService,
            build_model_scoped_qdrant_collections,
        )

        from app.services.vector_index_service import physical_index_prefix

        vector_store = QdrantVectorStore()
        target_models = await CollectionVectorLifecycleService(session).resolve_target_vector_models(collection.tenant_id)
        targets = build_model_scoped_qdrant_collections(collection.qdrant_collection_name, target_models)
        physical_targets = await vector_store.collection_names(physical_index_prefix(collection.qdrant_collection_name))
        legacy_targets = {collection.qdrant_collection_name, *(name for _, name in targets)}
        for target_name in sorted(legacy_targets):
            if await vector_store.collection_exists(target_name):
                await vector_store.delete_by_filter(target_name, {"source_id": str(doc_id)})
        for target_name in physical_targets:
            await vector_store.delete_by_filter(target_name, {"source_id": str(doc_id)})
    except Exception as exc:
        logger.warning(f"Vector cleanup failed for {doc_id} in {collection.qdrant_collection_name}: {exc}")


@router.post("/{collection_id}/upload-document")
async def upload_collection_document(
    collection_id: uuid.UUID,
    file: UploadFile = File(...),
    title: str | None = Form(None),
    source: str | None = Form(None),
    scope: str | None = Form(None),
    tags: str | None = Form(None),
    meta_fields: str | None = Form(None),
    memory_enabled: bool | None = Form(None),
    project_keys: str | None = Form(None),
    memory_scope_keys: str | None = Form(None),
    auto_ingest: bool = Form(True),
    session: AsyncSession = Depends(db_uow),
    user: UserCtx = Depends(get_current_user),
):
    from app.schemas.rag import IngestRequest
    from app.services.rag_event_publisher import RAGEventPublisher

    collection = await _resolve_collection(collection_id, session, user)
    await _require_collection_editor(session, user, collection)
    settings = get_settings()
    file_content = await file.read(settings.UPLOAD_MAX_BYTES + 1)
    if len(file_content) > settings.UPLOAD_MAX_BYTES:
        raise HTTPException(413, f"Uploaded file exceeds max size of {settings.UPLOAD_MAX_BYTES} bytes")

    doc_tags = []
    if tags:
        try:
            doc_tags = json.loads(tags)
        except json.JSONDecodeError:
            doc_tags = [t.strip() for t in tags.split(",") if t.strip()]
        if not isinstance(doc_tags, list) or any(not isinstance(tag, str) for tag in doc_tags):
            raise HTTPException(422, detail="tags must be a JSON array of strings")

    extra_meta: dict = {}
    if meta_fields:
        try:
            extra_meta = json.loads(meta_fields)
        except json.JSONDecodeError as exc:
            raise HTTPException(422, detail="meta_fields must be valid JSON") from exc
        if not isinstance(extra_meta, dict):
            raise HTTPException(422, detail="meta_fields must be a JSON object")
    def _parse_scope_keys(raw: str | None, field_name: str) -> list[str]:
        if not raw:
            return []
        try:
            values = json.loads(raw)
        except json.JSONDecodeError:
            if raw.lstrip().startswith(("[", "{")):
                raise HTTPException(status_code=422, detail=f"{field_name} must be a JSON array of strings")
            values = [part.strip() for part in raw.split(",") if part.strip()]
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            raise HTTPException(status_code=422, detail=f"{field_name} must be a JSON array of strings")
        return list(dict.fromkeys(value.strip().lower() for value in values if value.strip()))

    doc_project_keys = _parse_scope_keys(project_keys, "project_keys")
    doc_memory_scope_keys = _parse_scope_keys(memory_scope_keys, "memory_scope_keys")
    try:
        selected_scopes = list(dict.fromkeys([*doc_memory_scope_keys, *doc_project_keys]))
        if len(selected_scopes) > 1:
            raise ValueError("Choose exactly one memory scope for the document")
        await resolve_memory_scopes(session, selected_scopes or ["company"])
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    redis = get_redis_client()
    event_publisher = RAGEventPublisher(redis) if redis else None
    repo_factory = AsyncRepositoryFactory(session, collection.tenant_id)

    upload_service = CollectionDocumentUploadService(
        session=session,
        repo_factory=repo_factory,
        event_publisher=event_publisher,
    )

    result: dict[str, Any] | None = None
    try:
        result = await upload_service.upload_document(
            collection_id=collection_id,
            file_content=file_content,
            filename=file.filename or f"upload_{uuid.uuid4()}",
            user_id=uuid.UUID(str(user.id)),
            content_type=file.content_type,
            title=title,
            source=source,
            scope=scope,
            tags=doc_tags,
            meta_fields=extra_meta,
            memory_enabled=memory_enabled,
            project_keys=doc_project_keys,
            memory_scope_keys=doc_memory_scope_keys,
        )

        if auto_ingest:
            status_manager = RAGStatusManager(session, repo_factory, event_publisher)
            ingest_service = RAGIngestService(session, repo_factory, status_manager)
            await ingest_service.start_ingest(IngestRequest(document_id=uuid.UUID(result["doc_id"])))

        await session.commit()
        return result
    except Exception:
        await session.rollback()
        if result:
            original_key = (result.get("artifacts") or {}).get("original", {}).get("key")
            if original_key:
                persisted = True
                try:
                    from app.models.rag import RAGDocument
                    persisted = await session.scalar(
                        select(RAGDocument.id).where(RAGDocument.id == uuid.UUID(result["doc_id"]))
                    ) is not None
                except Exception:
                    # Preserve the object when persistence state cannot be
                    # established; deleting it could break a committed row.
                    logger.warning("Could not determine upload commit state document=%s", result.get("doc_id"), exc_info=True)
                if not persisted:
                    try:
                        await s3_manager.delete_object(settings.S3_BUCKET_RAG, original_key)
                    except Exception:
                        logger.warning("Failed to clean up failed collection upload document=%s", result.get("doc_id"), exc_info=True)
        raise


@router.get("/{collection_id}/documents")
async def list_collection_documents(
    collection_id: uuid.UUID,
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=500),
    status: str | None = Query(None),
    query: str | None = Query(None, max_length=200),
    session: AsyncSession = Depends(db_uow),
    user: UserCtx = Depends(get_current_user),
):
    from sqlalchemy import func as sa_func
    from app.models.rag import RAGDocument
    from app.models.rag_ingest import Source, DocumentCollectionMembership

    try:
        collection = await _resolve_collection(collection_id, session, user)

        if collection.collection_type != "document":
            raise HTTPException(status_code=400, detail="Not a document collection")

        base_q = (
            select(RAGDocument, Source.meta)
            .join(Source, RAGDocument.id == Source.source_id)
            .join(
                DocumentCollectionMembership,
                DocumentCollectionMembership.source_id == Source.source_id,
            )
            .where(
                DocumentCollectionMembership.collection_id == collection_id,
                DocumentCollectionMembership.tenant_id == collection.tenant_id,
            )
        )
        aggregate_status = func.coalesce(RAGDocument.agg_status, RAGDocument.status.cast(String))
        if status:
            if status in {"ready", "failed", "uploaded", "partial", "archived", "processing"}:
                if status == "processing":
                    base_q = base_q.where(aggregate_status.in_(["processing", "embedding", "chunked", "normalized"]))
                else:
                    base_q = base_q.where(aggregate_status == status)
            else:
                base_q = base_q.where(RAGDocument.status == status)
        normalized_query = (query or "").strip()
        if normalized_query:
            pattern = f"%{normalized_query}%"
            base_q = base_q.where(or_(
                RAGDocument.name.ilike(pattern),
                RAGDocument.filename.ilike(pattern),
                RAGDocument.title.ilike(pattern),
                RAGDocument.tags.cast(String).ilike(pattern),
            ))
        base_q = base_q.order_by(RAGDocument.created_at.desc())

        count_q = select(sa_func.count()).select_from(base_q.subquery())
        total = (await session.execute(count_q)).scalar() or 0

        status_rows = (await session.execute(
            select(aggregate_status, sa_func.count())
            .join(Source, RAGDocument.id == Source.source_id)
            .join(DocumentCollectionMembership, DocumentCollectionMembership.source_id == Source.source_id)
            .where(
                DocumentCollectionMembership.collection_id == collection_id,
                DocumentCollectionMembership.tenant_id == collection.tenant_id,
            )
            .group_by(aggregate_status)
        )).all()
        status_counts = {str(key or "uploaded"): int(count) for key, count in status_rows}
        stats = {
            "total": sum(status_counts.values()),
            "ready": status_counts.get("ready", 0),
            "failed": status_counts.get("failed", 0),
            "partial": status_counts.get("partial", 0),
            "archived": status_counts.get("archived", 0),
            "processing": sum(status_counts.get(key, 0) for key in ("processing", "embedding", "chunked", "normalized")),
            "uploaded": status_counts.get("uploaded", 0),
        }

        offset = (page - 1) * size
        rows = (await session.execute(base_q.offset(offset).limit(size))).all()

        items = []
        for doc, source_meta in rows:
            meta = normalize_document_source_meta(source_meta)
            document_meta = meta.get("document", {})
            collection_meta = meta.get("collection", {})
            artifacts = meta.get("artifacts", {})
            memory_meta = dict(meta.get("memory") or {})
            memory_policy = str(memory_meta.get("policy") or "collection")
            effective_memory_enabled = (
                bool(memory_meta.get("enabled"))
                if memory_policy == "explicit" or "enabled" in memory_meta
                else bool(collection.memory_enabled)
            )
            memory_inspection = await LongMemoryDocumentService(session).inspection(doc.id)

            agg_status = doc.agg_status
            if not agg_status:
                try:
                    from app.repositories.rag_status_repo import AsyncRAGStatusRepository

                    status_repo = AsyncRAGStatusRepository(session)
                    pipeline_nodes = await status_repo.get_pipeline_nodes(doc.id)
                    embedding_nodes = await status_repo.get_embedding_nodes(doc.id)
                    repo_factory_inner = AsyncRepositoryFactory(session, doc.tenant_id)
                    status_manager = RAGStatusManager(session, repo_factory_inner)
                    target_models = await status_manager._get_target_models(doc.id)
                    agg_status, _ = calculate_aggregate_status(
                        doc_id=doc.id,
                        pipeline_nodes=pipeline_nodes,
                        embedding_nodes=embedding_nodes,
                        target_models=target_models,
                    )
                except Exception:
                    agg_status = doc.status

            items.append({
                "id": str(doc.id),
                "name": doc.name or doc.filename,
                "filename": doc.filename,
                "status": doc.status,
                "agg_status": agg_status,
                "scope": document_meta.get("scope") or doc.scope,
                "tags": document_meta.get("tags") or doc.tags or [],
                "size_bytes": document_meta.get("size_bytes") or doc.size_bytes or doc.size,
                "content_type": document_meta.get("content_type") or doc.content_type,
                "created_at": doc.created_at.isoformat() if doc.created_at else None,
                "updated_at": doc.updated_at.isoformat() if doc.updated_at else None,
                "collection_row_id": collection_meta.get("row_id"),
                "title": document_meta.get("title") or doc.title,
                "source": document_meta.get("source"),
                "doc_scope": document_meta.get("scope"),
                "s3_key": artifacts.get("original", {}).get("key"),
                "document": document_meta,
                "collection": collection_meta,
                "memory": {
                    "policy": memory_policy,
                    "enabled": bool(memory_meta.get("enabled")) if "enabled" in memory_meta else None,
                    "effective_enabled": effective_memory_enabled,
                    "project_keys": list(memory_meta.get("project_keys") or []),
                    "scope_keys": list(memory_meta.get("scope_keys") or []),
                    "extraction_status": "deleted" if memory_inspection["action"] == "delete" and memory_inspection["status"] == "completed" else memory_inspection["status"],
                    "extraction_metrics": memory_inspection["progress"],
                },
                "artifacts": {
                    kind: artifact for kind, artifact in artifacts.items() if artifact.get("key")
                },
                "meta_fields": {},
            })

        if collection.table_name and collection.fields and items:
            row_id_map = {}
            for item in items:
                rid = item.get("collection_row_id")
                if rid:
                    row_id_map[rid] = item

            if row_id_map:
                non_file_fields = [
                    f["name"] for f in collection.fields if f.get("data_type") != "file"
                ]
                if non_file_fields:
                    from sqlalchemy import text as sa_text
                    cols = ", ".join(non_file_fields)
                    placeholders = ", ".join([f":rid_{i}" for i in range(len(row_id_map))])
                    params = {f"rid_{i}": rid for i, rid in enumerate(row_id_map.keys())}
                    q = sa_text(
                        f"SELECT id::text, {cols} FROM {collection.table_name} WHERE id::text IN ({placeholders})"
                    )
                    dyn_rows = (await session.execute(q, params)).mappings().all()
                    for drow in dyn_rows:
                        rid = drow["id"]
                        if rid in row_id_map:
                            meta_fields = {}
                            for fname in non_file_fields:
                                val = drow.get(fname)
                                if val is not None:
                                    meta_fields[fname] = val
                            row_id_map[rid]["meta_fields"] = meta_fields

        return {"items": items, "total": total, "page": page, "size": size, "has_more": offset + size < total, "stats": stats}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to list collection documents: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{collection_id}/documents")
async def delete_collection_documents(
    collection_id: uuid.UUID,
    doc_ids: list[str] = Query(..., alias="ids"),
    session: AsyncSession = Depends(db_uow),
    user: UserCtx = Depends(get_current_user),
):
    from sqlalchemy import delete as sa_delete, text
    from app.models.rag import RAGDocument
    from app.models.rag_ingest import RAGStatus, Source, DocumentCollectionMembership

    try:
        collection = await _resolve_collection(collection_id, session, user)
        await _require_collection_editor(session, user, collection)

        if collection.collection_type != "document":
            raise HTTPException(status_code=400, detail="Not a document collection")

        settings = get_settings()
        deleted_count = 0
        not_found_ids: list[str] = []
        skipped_foreign_ids: list[str] = []
        failed_ids: list[str] = []
        storage_cleanup: list[tuple[uuid.UUID, str | None]] = []

        # Lock-taking document mutations must use the same stable order as
        # tenant reassignment, regardless of caller order. Canonical UUID text
        # also deduplicates alternate textual spellings of the same ID.
        requested_ids: dict[uuid.UUID, str] = {}
        invalid_ids: list[str] = []
        seen_invalid_ids: set[str] = set()
        for raw_id in doc_ids:
            try:
                parsed_id = uuid.UUID(raw_id)
            except ValueError:
                if raw_id not in seen_invalid_ids:
                    invalid_ids.append(raw_id)
                    seen_invalid_ids.add(raw_id)
            else:
                requested_ids.setdefault(parsed_id, str(parsed_id))
        ordered_doc_ids = sorted(requested_ids)

        # Preflight shared document mutations before deleting any one document.
        # A document can be visible through this collection and still be shared
        # with another collection whose effective ACL denies access.
        for did in ordered_doc_ids:
            membership = await _resolve_document_membership(
                session=session,
                tenant_id=collection.tenant_id,
                collection_id=collection_id,
                doc_id=did,
            )
            if membership.in_tenant and not membership.in_collection:
                continue
            await require_document_content_access(
                session,
                user,
                document_id=did,
                tenant_id=collection.tenant_id,
            )

        for did in ordered_doc_ids:
            did_str = requested_ids[did]

            membership = await _resolve_document_membership(
                session=session,
                tenant_id=collection.tenant_id,
                collection_id=collection_id,
                doc_id=did,
            )
            source: Source | None = membership.source

            if membership.in_tenant and not membership.in_collection:
                skipped_foreign_ids.append(str(did))
                continue

            if membership.in_tenant:
                source = membership.source
            else:
                # Orphan mode: Source row missing. We still allow delete if the document
                # belongs to this tenant; cleanup will fallback to tenant/doc prefix.
                doc_row = (
                    await session.execute(
                        select(RAGDocument).where(
                            RAGDocument.id == did,
                            RAGDocument.tenant_id == collection.tenant_id,
                        )
                    )
                ).scalar_one_or_none()
                if not doc_row:
                    not_found_ids.append(str(did))
                    continue

            # Stop active ingest/index tasks before physical deletion.
            try:
                repo_factory = AsyncRepositoryFactory(session, collection.tenant_id)
                status_manager = RAGStatusManager(session, repo_factory, event_publisher=None)
                await _stop_pipeline_and_revoke(status_manager, did)
            except Exception as exc:
                logger.warning(f"Failed to stop ingest before delete for {did}: {exc}")

            try:
                meta = normalize_document_source_meta((source.meta or {}) if source else {})
                original_key = meta.get("artifacts", {}).get("original", {}).get("key")
                row_id = meta.get("collection", {}).get("row_id")
                if row_id and collection.table_name:
                    try:
                        await session.execute(
                            text(f"DELETE FROM {collection.table_name} WHERE id = :rid"),
                            {"rid": row_id},
                        )
                    except Exception as exc:
                        logger.warning(f"Row delete failed for {row_id}: {exc}")

                existing_document = await session.get(RAGDocument, did)
                if existing_document is not None:
                    await LongMemoryDocumentService(session).enqueue(did, "delete")
                await session.execute(sa_delete(RAGStatus).where(RAGStatus.doc_id == did))
                await session.execute(
                    sa_delete(DocumentCollectionMembership).where(
                        DocumentCollectionMembership.source_id == did,
                        DocumentCollectionMembership.collection_id == collection_id,
                    )
                )
                if source:
                    await session.delete(source)

                doc_q = select(RAGDocument).where(
                    RAGDocument.id == did,
                    RAGDocument.tenant_id == collection.tenant_id,
                )
                doc = (await session.execute(doc_q)).scalar_one_or_none()
                if doc:
                    await session.delete(doc)
                    deleted_count += 1
                    storage_cleanup.append((did, original_key))
                else:
                    not_found_ids.append(str(did))
            except Exception as exc:
                logger.error(f"Document delete failed for {did}: {exc}", exc_info=True)
                failed_ids.append(str(did))
                continue

        failed_ids.extend(invalid_ids)

        if deleted_count > 0:
            # Membership count and document status are derived on read. Refresh the
            # persisted cache after commit so this transaction never takes a
            # Collection lock after it has locked/deleted document rows.
            status_manager = RAGStatusManager(
                session,
                AsyncRepositoryFactory(session, collection.tenant_id),
                event_publisher=None,
            )
            status_manager.schedule_collection_projection(collection_id)

        tenant_id = collection.tenant_id
        await session.commit()
        for did, original_key in storage_cleanup:
            try:
                if original_key and not await s3_manager.delete_object(settings.S3_BUCKET_RAG, original_key):
                    logger.warning("S3 object cleanup failed document=%s", did)
                prefix = f"{tenant_id}/{did}/"
                if not await s3_manager.delete_folder(settings.S3_BUCKET_RAG, prefix):
                    logger.warning("S3 prefix cleanup failed document=%s", did)
            except Exception:
                logger.warning("S3 cleanup failed document=%s", did, exc_info=True)
            await _cleanup_document_vectors(collection, session, did)
        return {
            "deleted": deleted_count,
            "collection_id": str(collection_id),
            "not_found": not_found_ids,
            "skipped_foreign": skipped_foreign_ids,
            "failed": failed_ids,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to delete collection documents: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{collection_id}/reindex")
async def reindex_collection_documents(
    collection_id: uuid.UUID,
    session: AsyncSession = Depends(db_uow),
    user: UserCtx = Depends(get_current_user),
):
    from app.models.rag_ingest import DocumentCollectionMembership
    from app.services.rag_event_publisher import RAGEventPublisher

    try:
        collection = await _resolve_collection(collection_id, session, user)
        await _require_collection_editor(session, user, collection)
        if collection.collection_type != "document":
            raise HTTPException(status_code=400, detail="Not a document collection")

        doc_ids = (
            await session.execute(
                select(DocumentCollectionMembership.source_id).where(
                    DocumentCollectionMembership.collection_id == collection_id,
                    DocumentCollectionMembership.tenant_id == collection.tenant_id,
                )
            )
        ).scalars().all()

        if not doc_ids:
            return {
                "status": "ok",
                "collection_id": str(collection_id),
                "total": 0,
                "queued": 0,
                "skipped": 0,
                "failed": 0,
                "items": [],
            }

        for doc_id in doc_ids:
            await require_document_content_access(
                session,
                user,
                document_id=doc_id,
                tenant_id=collection.tenant_id,
            )

        redis = get_redis_client()
        event_publisher = RAGEventPublisher(redis) if redis else None
        repo_factory = AsyncRepositoryFactory(session, collection.tenant_id)
        status_manager = RAGStatusManager(session, repo_factory, event_publisher)

        queued = 0
        skipped = 0
        failed = 0
        items: list[dict] = []

        for doc_id in doc_ids:
            try:
                ingest_policy = await status_manager.get_ingest_policy(doc_id)
                if not ingest_policy.get("start_allowed", False):
                    skipped += 1
                    items.append({
                        "document_id": str(doc_id),
                        "status": "skipped",
                        "reason": ingest_policy.get("start_reason") or "ingest_not_allowed",
                    })
                    continue

                from app.schemas.common import Step
                ingest_service = RAGIngestService(session, repo_factory, status_manager)
                await ingest_service.retry_failed(doc_id, Step.EXTRACT)
                queued += 1
                items.append({
                    "document_id": str(doc_id),
                    "status": "queued",
                })
            except Exception as exc:
                failed += 1
                items.append({
                    "document_id": str(doc_id),
                    "status": "failed",
                    "error": str(exc),
                })
                logger.warning(
                    "collection_document_reindex_enqueue_failed",
                    extra={
                        "collection_id": str(collection_id),
                        "document_id": str(doc_id),
                        "error": str(exc),
                    },
                )

        await CollectionService(session).sync_collection_status(collection, persist=False)
        await session.commit()

        return {
            "status": "ok",
            "collection_id": str(collection_id),
            "total": len(doc_ids),
            "queued": queued,
            "skipped": skipped,
            "failed": failed,
            "items": items,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to start collection reindex: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
