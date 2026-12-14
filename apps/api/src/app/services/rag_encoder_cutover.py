"""Guard configuration changes that would leave document search without an index."""
from uuid import UUID

from sqlalchemy import and_, exists, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError
from app.models.collection import Collection
from app.models.model_registry import Model, ModelStatus, ModelType
from app.models.rag import RAGDocument
from app.models.rag_ingest import DocumentCollectionMembership, RAGIndexPublication, RAGIngestRun, RAGStatus, Source
from app.services.model_capabilities import embedding_fingerprint
from app.services.vector_index_service import physical_index_name, physical_index_prefix


async def lock_encoder_changes(session: AsyncSession, *, shared: bool = False) -> None:
    lock = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    await session.execute(text(f"SELECT {lock}(hashtext('rag-document-encoder-cutover'))"))


def changes_encoder_identity(model: Model, values: dict) -> bool:
    for key in (
        "alias", "provider", "connector", "provider_model_name", "base_url", "instance_id",
        "model_version", "embedding_dimensions", "max_input_tokens", "vector_normalized",
    ):
        if key in values:
            previous = getattr(model, key, None)
            proposed = values[key]
            if key == "instance_id":
                previous, proposed = str(previous or ""), str(proposed or "")
            if proposed != previous:
                return True
    if "extra_config" in values:
        previous, proposed = model.extra_config or {}, values["extra_config"] or {}
        return any(previous.get(key) != proposed.get(key) for key in (
            "base_url", "revision", "vector_dim", "dimensions", "max_tokens",
        ))
    return False


async def protect_indexed_encoder(session: AsyncSession, alias: str) -> None:
    has_indexes = exists(select(RAGStatus.id).where(
        RAGStatus.node_type == "index", RAGStatus.node_key == alias,
        (RAGStatus.status == "completed") | (RAGStatus.metrics_json["embedding_fingerprint"].astext.is_not(None)),
    ))
    active_ingest = exists(select(RAGIngestRun.id).join(RAGDocument, RAGDocument.id == RAGIngestRun.doc_id).where(
        RAGIngestRun.target_models.contains([alias]),
        RAGIngestRun.status.in_(("queued", "running")),
        RAGIngestRun.generation == RAGDocument.ingest_generation,
    ))
    if await session.scalar(select(has_indexes | active_ingest)):
        raise ConflictError(
            "This encoder has document indexes or active ingest. Prepare a separate embedding model and index it before switching.",
            details={"model_alias": alias, "reason": "encoder_in_use"},
        )


async def get_default_encoder(session: AsyncSession, *, exclude_id: UUID | None = None) -> Model | None:
    query = select(Model).where(
        Model.type == ModelType.EMBEDDING, Model.enabled.is_(True),
        Model.status == ModelStatus.AVAILABLE, Model.deleted_at.is_(None),
    )
    if exclude_id is not None:
        query = query.where(Model.id != exclude_id)
    return await session.scalar(query.order_by(Model.default_for_type.desc(), Model.created_at, Model.id).limit(1))


async def require_document_index_coverage(
    session: AsyncSession, candidate: Model | None, *, tenant_id: UUID | None = None,
) -> None:
    """Only cut over after every previously searchable document has a new publication."""
    collections = select(Collection.id, Collection.qdrant_collection_name).where(
        Collection.collection_type == "document",
        Collection.qdrant_collection_name.is_not(None),
        Collection.is_active.is_(True),
        Collection.lifecycle_status != "deprecated",
    )
    if tenant_id is not None:
        collections = collections.where(Collection.tenant_id == tenant_id)

    fingerprint = None
    if candidate is not None:
        try:
            fingerprint = embedding_fingerprint(candidate)
        except ValueError:
            # Unverified encoders have no provably compatible generation.
            pass

    for collection_id, base in await session.execute(collections):
        namespace = physical_index_prefix(base)
        prior_collection = RAGStatus.metrics_json["collection"].astext
        legacy_collection = func.coalesce(Source.meta["collection"]["id"].astext, Source.meta["collection_id"].astext)
        was_searchable = exists(select(RAGIndexPublication.document_id).where(
            RAGIndexPublication.document_id == RAGDocument.id,
            RAGIndexPublication.collection_name.startswith(namespace, autoescape=True),
        )) | exists(select(RAGStatus.id).where(
            RAGStatus.doc_id == RAGDocument.id, RAGStatus.node_type == "index",
            or_(RAGStatus.status == "completed", RAGStatus.metrics_json["embedding_fingerprint"].astext.is_not(None)),
            or_(
                prior_collection == base,
                prior_collection.startswith(f"{base}__", autoescape=True),
                prior_collection.startswith(namespace, autoescape=True),
                and_(prior_collection.is_(None), legacy_collection == str(collection_id)),
            ),
        ).correlate(RAGDocument, Source))
        ingest_active = exists(select(RAGIngestRun.id).where(
            RAGIngestRun.doc_id == RAGDocument.id,
            RAGIngestRun.generation == RAGDocument.ingest_generation,
            RAGIngestRun.status.in_(("queued", "running")),
        ))
        missing = (
            select(RAGDocument.id)
            .join(DocumentCollectionMembership, DocumentCollectionMembership.source_id == RAGDocument.id)
            .outerjoin(Source, Source.source_id == RAGDocument.id)
            .where(DocumentCollectionMembership.collection_id == collection_id,
                   RAGDocument.status != "archived", or_(was_searchable, ingest_active))
        )
        if fingerprint:
            ready = exists(select(RAGIndexPublication.document_id).where(
                RAGIndexPublication.document_id == RAGDocument.id,
                RAGIndexPublication.collection_name == physical_index_name(base, fingerprint),
                RAGIndexPublication.chunks_key == func.coalesce(
                    Source.meta["artifacts"]["chunks"]["key"].astext, Source.meta["chunks_key"].astext,
                ),
            ).correlate(RAGDocument, Source))
            missing = missing.where(~ready)
        if await session.scalar(missing.limit(1)) is not None:
            raise ConflictError(
                "The replacement embedding model has not published indexes for all searchable documents.",
                details={"reason": "encoder_index_not_ready", "collection_id": str(collection_id),
                         "model_alias": candidate.alias if candidate else None},
            )
