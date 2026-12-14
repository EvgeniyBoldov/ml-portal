"""Capture cleanup targets while document relationships still exist."""
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.collection import Collection
from app.models.rag import RAGDocument
from app.models.rag_ingest import DocumentCollectionMembership, RAGArtifactCleanup, Source
from app.services.document_artifacts import normalize_document_source_meta
from app.storage.paths import get_document_prefix


async def enqueue_artifact_cleanup(
    session: AsyncSession, document: RAGDocument, *, collection_base: str | None = None,
) -> Source | None:
    return await enqueue_cleanup_targets(
        session, document.id, document.tenant_id,
        storage_keys=(document.s3_key_raw, document.s3_key_processed),
        collection_base=collection_base,
    )


async def enqueue_cleanup_targets(
    session: AsyncSession, document_id: UUID, tenant_id: UUID | None, *,
    storage_keys: tuple[str | None, ...] = (), collection_base: str | None = None,
) -> Source | None:
    source = await session.get(Source, document_id)
    bases = set(filter(None, (await session.scalars(
        select(Collection.qdrant_collection_name)
        .join(DocumentCollectionMembership, DocumentCollectionMembership.collection_id == Collection.id)
        .where(DocumentCollectionMembership.source_id == document_id)
    )).all()))
    if collection_base:
        bases.add(collection_base)
    tenant_ids = {owner for owner in (tenant_id, source.tenant_id if source else None) if owner}
    keys = set(filter(None, storage_keys))
    if source:
        meta = normalize_document_source_meta(source.meta)
        historical_base = meta["collection"].get("qdrant_collection_name")
        if isinstance(historical_base, str) and historical_base:
            bases.add(historical_base)
        keys.update(artifact["key"] for artifact in meta["artifacts"].values() if artifact.get("key"))
        for artifact in (meta.get("embedding_artifacts") or {}).values():
            key = artifact.get("key") if isinstance(artifact, dict) else artifact
            if isinstance(key, str) and key:
                keys.add(key)
    await session.execute(insert(RAGArtifactCleanup).values(
        document_id=document_id,
        payload={
            "bucket": get_settings().S3_BUCKET_RAG,
            "prefixes": sorted(f"{get_document_prefix(tenant_id, document_id)}/" for tenant_id in tenant_ids),
            "keys": sorted(keys),
            "vector_bases": sorted(bases | {f"{tenant_id}__documents" for tenant_id in tenant_ids}),
            "legacy_tenants": sorted(str(tenant_id) for tenant_id in tenant_ids),
        },
    ).on_conflict_do_nothing(index_elements=[RAGArtifactCleanup.document_id]))
    return source
