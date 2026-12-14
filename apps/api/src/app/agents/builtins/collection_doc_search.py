"""
Collection Document Search Tool — векторный поиск по document-коллекциям.

Ищет в dedicated Qdrant-коллекции (collection.qdrant_collection_name),
которая создаётся при создании document-collection (coll_{slug}).
Обогащает результаты метаданными из динамической таблицы и именами документов.
"""
from __future__ import annotations

import asyncio
import uuid
from typing import Any, ClassVar, Dict, List, Optional
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.agents.context import ToolContext, ToolResult
from app.agents.handlers.versioned_tool import VersionedTool, register_tool, tool_version
from app.core.logging import get_logger
from app.services.chat_artifact_reference_service import ArtifactTarget, ChatArtifactReferenceService
from app.services.rag_index_publication import visible_index_hits
from app.models.rag import DocumentStatus, RAGDocument
from app.models.rag_ingest import DocumentCollectionMembership

logger = get_logger(__name__)

_INPUT_SCHEMA_V1 = {
    "type": "object",
    "properties": {
        "collection_slug": {
            "type": "string",
            "description": "Slug of the document collection to search in",
        },
        "query": {
            "type": "string",
            "description": "Natural language search query",
        },
        "k": {
            "type": "integer",
            "description": "Number of results to return (default: 5, max: 20)",
            "default": 5,
            "minimum": 1,
            "maximum": 20,
        },
        "filters": {
            "type": "object",
            "description": "Optional collection field filters (eq semantics, list means IN).",
            "additionalProperties": True,
        },
    },
    "required": ["collection_slug", "query"],
}

_OUTPUT_SCHEMA_V1 = {
    "type": "object",
    "properties": {
        "hits": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "source_name": {"type": "string"},
                    "score": {"type": "number"},
                    "page": {"type": "integer"},
                    "locations": {"type": "array", "items": {"type": "object"}},
                    "artifact_id": {"type": ["string", "null"]},
                    "artifact": {"type": ["object", "null"], "description": "Normalized, content-free artifact passport"},
                    "metadata": {"type": "object"},
                },
            },
        },
        "total": {"type": "integer"},
        "partial": {"type": "boolean", "description": "Some targets were unavailable or candidate filtering exhausted the search budget"},
        "collection": {"type": "string"},
        "applied_filters": {"type": "object"},
    },
}


@register_tool
class CollectionDocSearchTool(VersionedTool):
    """
    Векторный поиск по document-коллекциям.

    Document-коллекции хранят файлы, прошедшие RAG pipeline.
    Вектора лежат в dedicated Qdrant collection, привязанной к самой
    document-коллекции (`collection.qdrant_collection_name`).

    Результаты обогащаются:
    - именами документов-источников
    - метаданными из динамической таблицы коллекции (title, source и т.д.)
    """

    tool_slug: ClassVar[str] = "collection.doc_search"
    domains: ClassVar[list] = ["collection.document"]
    name: ClassVar[str] = "Collection Document Search"
    description: ClassVar[str] = (
        "Semantic search within a document collection. "
        "Finds relevant text fragments from uploaded documents "
        "using vector similarity. Returns text, source document name, "
        "relevance score, and collection metadata."
    )

    @staticmethod
    def _prefilter_payload_key(field_name: str) -> str:
        safe = "".join(ch if ch.isalnum() else "_" for ch in str(field_name))
        return f"pf_{safe.lower()}"

    def _build_qdrant_prefilter(self, filters: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not filters:
            return None
        must: List[tuple[str, Any]] = []
        for key, value in filters.items():
            payload_key = self._prefilter_payload_key(key)
            must.append((payload_key, value))
        return {"must": must} if must else None

    @tool_version(
        version="1.0.0",
        input_schema=_INPUT_SCHEMA_V1,
        output_schema=_OUTPUT_SCHEMA_V1,
        description="Vector search in dedicated Qdrant collection for document collections",
    )
    async def v1_0_0(self, ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
        from app.agents.runtime.rerank_client import (
            RerankClientError,
            apply_rerank_to_items,
            rerank_scores,
        )
        from app.adapters.impl.qdrant import QdrantVectorStore
        from app.core.db import get_session_factory
        from app.services.collection.vector_lifecycle import (
            CollectionVectorLifecycleService,
        )
        from app.services.collection_service import CollectionService

        log = ctx.tool_notes("collection.doc_search")

        if not ctx.chat_id:
            return ToolResult.fail("Document search file references require a chat context.", logs=log.entries_dict())

        collection_slug = args["collection_slug"]
        query = args["query"]
        try:
            k = min(int(args.get("k", 5)), 20)
        except (TypeError, ValueError):
            k = 5
        filters = args.get("filters", {}) or {}

        log.info(
            "Starting document collection search",
            collection=collection_slug,
            query=query[:100],
            k=k,
        )

        try:
            session_factory = get_session_factory()
            async with session_factory() as session:
                # 1. Resolve collection
                service = CollectionService(session)
                collection = await service.get_by_slug(collection_slug)
                if not collection:
                    log.error("Collection not found", collection=collection_slug)
                    return ToolResult.fail(
                        f"Collection '{collection_slug}' not found",
                        logs=log.entries_dict(),
                    )
                if collection_slug and str(collection.slug) != collection_slug:
                    log.error(
                        "Collection slug mismatch",
                        expected=collection_slug,
                        actual=collection.slug,
                    )
                    return ToolResult.fail(
                        f"Collection slug mismatch: expected '{collection_slug}', got '{collection.slug}'",
                        logs=log.entries_dict(),
                    )
                log.info(
                    "Resolved collection",
                    slug=collection.slug,
                    qdrant_collection_name=collection.qdrant_collection_name,
                    collection_type=collection.collection_type,
                )

                if collection.collection_type != "document":
                    log.error("Not a document collection", type=collection.collection_type)
                    return ToolResult.fail(
                        f"Collection '{collection_slug}' is not a document collection "
                        f"(type={collection.collection_type}). Use collection.table.search for table collections.",
                        logs=log.entries_dict(),
                    )

                if not collection.qdrant_collection_name:
                    log.error("No Qdrant collection configured")
                    return ToolResult.fail(
                        f"Collection '{collection_slug}' has no Qdrant collection configured.",
                        logs=log.entries_dict(),
                    )
                validation_error = self._validate_filters(collection, filters)
                if validation_error:
                    return ToolResult.fail(validation_error, logs=log.entries_dict())

                # 2. Resolve effective embedding target models and model-scoped collections
                vector_store = QdrantVectorStore()
                vector_lifecycle = CollectionVectorLifecycleService(session)
                target_models = await vector_lifecycle.resolve_target_vector_models(collection.tenant_id)
                if not target_models:
                    log.error("Cannot determine embedding target models")
                    return ToolResult.fail(
                        "Cannot determine embedding model for this collection.",
                        logs=log.entries_dict(),
                    )

                from app.services.vector_index_service import VectorIndexService, VectorIndexTarget
                indexes = VectorIndexService(session)
                search_targets: list[tuple[VectorIndexTarget, str, dict | None]] = []
                partial = False
                for alias in dict.fromkeys(target_models):
                    try:
                        target = await indexes.resolve(collection.qdrant_collection_name, alias)
                        addresses = await indexes.search_targets(collection.qdrant_collection_name, target, vector_store)
                    except SQLAlchemyError:
                        raise
                    except Exception as exc:
                        log.warning("Document index unavailable", alias=alias, error_type=type(exc).__name__)
                        partial = True
                        continue
                    partial = partial or not addresses
                    search_targets.extend((target, name, compatibility_filter) for name, compatibility_filter in addresses)
                if not search_targets:
                    return ToolResult.fail("Selected embedding indexes are not ready; reindex this collection.", logs=log.entries_dict())

                # 3. Search in all target Qdrant collections with payload-level prefilter
                qdrant_prefilter = self._build_qdrant_prefilter(filters) if filters else None
                candidate_groups: list[tuple[str, str, dict]] = []
                queried = False
                query_vectors: dict[str, list[float]] = {}
                for target, candidate_name, compatibility_filter in search_targets:
                    model_alias = target.model_alias
                    from app.services.bounded_embeddings import embed_texts_bounded
                    try:
                        if target.fingerprint not in query_vectors:
                            vectors = await asyncio.to_thread(embed_texts_bounded, target.embedding_service, [query])
                            query_vectors[target.fingerprint] = vectors[0]
                    except Exception as exc:
                        log.warning("Document query embedding failed", alias=model_alias, error_type=type(exc).__name__)
                        partial = True
                        continue
                    excluded_ids = set()
                    candidate_filter = indexes.merge_filters(qdrant_prefilter, compatibility_filter)
                    model_results = []
                    for _ in range(4):
                        try:
                            candidates = await vector_store.search(
                                collection=candidate_name,
                                query=query_vectors[target.fingerprint],
                                top_k=k * 4,
                                filter=candidate_filter,
                                excluded_point_ids=list(excluded_ids),
                            )
                        except Exception as exc:
                            log.warning("Document vector search failed", alias=model_alias,
                                        collection=candidate_name, error_type=type(exc).__name__)
                            partial = True
                            break
                        queried = True
                        model_results = await visible_index_hits(
                            session, [(candidate_name, target.collection_name, hit) for hit in candidates],
                        )
                        visible_ids = {hit["id"] for hit in model_results}
                        rejected = {hit["id"] for hit in candidates} - visible_ids
                        if len(candidates) < k * 4 or not rejected:
                            break
                        if rejected <= excluded_ids:
                            partial = True
                            break
                        excluded_ids.update(rejected)
                    else:
                        partial = True

                    for hit in model_results:
                        payload = hit.setdefault("payload", {})
                        payload.setdefault("embed_model_alias", model_alias)
                        payload.setdefault("qdrant_collection_name", candidate_name)
                    candidate_groups.extend((candidate_name, target.collection_name, hit) for hit in model_results)
                if not queried:
                    return ToolResult.fail("Document search could not query any selected index.", logs=log.entries_dict())
                results = await visible_index_hits(session, candidate_groups)
                partial = partial or len(results) != len(candidate_groups)
                log.info(
                    "Qdrant search completed",
                    qdrant_collection_name=collection.qdrant_collection_name,
                    results_count=len(results),
                    top_k=k * 4,
                    filters_applied=bool(filters),
                )

                candidate_ids = set()
                candidates = []
                for hit in results:
                    payload = hit["payload"]
                    try:
                        source_id = uuid.UUID(str(payload.get("source_id")))
                    except ValueError:
                        continue
                    candidate_ids.add(source_id)
                    payload["source_id"] = str(source_id)
                    candidates.append(hit)

                membership_map = {}
                if candidate_ids:
                    memberships = await session.scalars(
                        select(DocumentCollectionMembership)
                        .join(RAGDocument, RAGDocument.id == DocumentCollectionMembership.source_id)
                        .where(
                            DocumentCollectionMembership.collection_id == collection.id,
                            DocumentCollectionMembership.source_id.in_(candidate_ids),
                            RAGDocument.status != DocumentStatus.ARCHIVED.value,
                        )
                    )
                    membership_map = {str(item.source_id): item for item in memberships.all()}

                # The collection's current membership governs visibility even
                # when Qdrant still holds points for old memberships.
                results = [hit for hit in candidates if hit["payload"]["source_id"] in membership_map]
                if not results:
                    log.info("No results found")
                    return ToolResult.ok(
                        data={"hits": [], "total": 0, "collection": collection.slug, "applied_filters": filters or {},
                              **({"partial": True} if partial else {})},
                        delivery="direct",
                        logs=log.entries_dict(),
                    )

                # Fuse model rankings, not incomparable raw cosine scores.
                from app.services.vector_rank_fusion import fuse_vector_hits
                sorted_hits = fuse_vector_hits(results)[: k * 4]
                log.info("Deduplicated hits", dedup_count=len(sorted_hits))

                # 6.1 Rerank results (required for document collections)
                rerank_inputs = [
                    str(hit.get("payload", {}).get("text") or "")
                    for hit in sorted_hits
                ]
                try:
                    reranked = await rerank_scores(
                        session=session,
                        query=query,
                        documents=rerank_inputs,
                        top_k=len(rerank_inputs),
                    )
                    sorted_hits = apply_rerank_to_items(sorted_hits, reranked, score_field="score")
                    sorted_hits = sorted_hits[:k]
                    log.info("Rerank applied", rerank_count=len(reranked), post_rerank_count=len(sorted_hits))
                except RerankClientError as exc:
                    log.error("Rerank required but unavailable", error=str(exc))
                    return ToolResult.fail(
                        "Document search requires rerank, but rerank service is unavailable.",
                        logs=log.entries_dict(),
                    )

                # 7. Enrich with source names
                source_ids = list(
                    {h["payload"].get("source_id") for h in sorted_hits if h.get("payload", {}).get("source_id")}
                )
                source_names = await self._get_source_names(session, source_ids)
                # Read collection metadata through the current membership.
                row_ids = list({
                    str(membership.collection_row_id)
                    for source_id in source_ids
                    if (membership := membership_map[source_id]).collection_row_id is not None
                })
                row_meta = await self._get_row_metadata(session, collection, row_ids)

                # 9. Format response
                hits = []
                sources = []
                for hit in sorted_hits:
                    payload = hit.get("payload", {})
                    source_id = payload.get("source_id", "")
                    membership = membership_map[source_id]
                    row_id = str(membership.collection_row_id) if membership.collection_row_id else None

                    text = payload.get("text", "").strip()
                    if len(text) > 500:
                        text = text[:497] + "..."

                    source_name = source_names.get(source_id, "Без названия")
                    meta = row_meta.get(row_id, {}) if row_id else {}
                    artifact_service = ChatArtifactReferenceService(session)
                    reference = await artifact_service.register(
                        chat_id=ctx.chat_id,
                        owner_id=ctx.user_id,
                        target=ArtifactTarget(
                            kind="collection_document",
                            target_id=str(membership.id),
                            collection_id=collection.id,
                            display_name=source_name,
                            metadata={"status": "ready", "description": source_name},
                            source_id=source_id,
                            source_type="rag_document",
                        ),
                    )
                    artifact_id = str(reference.id)
                    artifact = artifact_service.manifest(reference)

                    hit_entry = {
                        "text": text,
                        "source_name": source_name,
                        "score": round(hit["score"], 3),
                        "page": payload.get("page", 0),
                        "artifact_id": artifact_id,
                        "artifact": artifact,
                    }
                    if meta:
                        hit_entry["metadata"] = meta

                    if payload.get("locations"):
                        hit_entry["locations"] = payload["locations"]

                    hits.append(hit_entry)

                    sources.append({
                        "source_id": source_id,
                        "source_name": source_name,
                        "title": source_name,
                        "artifact_id": artifact_id,
                        "artifact": artifact,
                        "chunk_id": payload.get("chunk_id"),
                        **({"locations": payload["locations"]} if payload.get("locations") else {}),
                        "text": text[:200],
                        "page": payload.get("page", 0),
                        "score": round(hit["score"], 3),
                        "meta": meta,
                    })

                log.info(
                    "Search completed",
                    hits_count=len(hits),
                    top_score=round(sorted_hits[0]["score"], 3) if sorted_hits else 0,
                )

                # Artifact references must outlive this tool-owned session.
                await session.commit()
                return ToolResult.ok(
                    data={
                        "hits": hits,
                        "total": len(hits),
                        **({"partial": True} if partial else {}),
                        "collection": collection.slug,
                        "applied_filters": filters or {},
                    },
                    sources=sources,
                    delivery="direct",
                    logs=log.entries_dict(),
                )

        except Exception as e:
            logger.error(f"Collection doc search failed: {e}", exc_info=True)
            log.error("Search failed", error=str(e))
            return ToolResult.fail(f"Search failed: {str(e)}", logs=log.entries_dict())

    async def _get_source_names(
        self, session: Any, source_ids: List[str]
    ) -> Dict[str, str]:
        """Batch-fetch document names by source_id."""
        if not source_ids:
            return {}
        from sqlalchemy import select

        result = await session.execute(
            select(RAGDocument.id, RAGDocument.name, RAGDocument.title, RAGDocument.filename).where(
                RAGDocument.id.in_([uuid.UUID(sid) for sid in source_ids])
            )
        )
        return {
            str(row.id): (row.name or row.title or row.filename or "Без названия")
            for row in result.fetchall()
        }

    async def _get_row_metadata(
        self, session: Any, collection: Any, row_ids: List[str]
    ) -> Dict[str, Dict[str, str]]:
        """Fetch metadata from the dynamic table for given row_ids."""
        if not row_ids or not collection.table_name or not collection.fields:
            return {}

        non_file_fields = [
            f["name"]
            for f in collection.fields
            if f.get("data_type") != "file" and f.get("used_in_prompt_context", False)
        ]
        if not non_file_fields:
            return {}

        from sqlalchemy import text as sa_text

        cols = ", ".join(non_file_fields)
        placeholders = ", ".join([f":rid_{i}" for i in range(len(row_ids))])
        params = {f"rid_{i}": rid for i, rid in enumerate(row_ids)}

        q = sa_text(
            f"SELECT id::text, {cols} FROM {collection.table_name} "
            f"WHERE id::text IN ({placeholders})"
        )
        rows = (await session.execute(q, params)).mappings().all()

        result: Dict[str, Dict[str, str]] = {}
        for row in rows:
            rid = row["id"]
            meta: Dict[str, str] = {}
            for fname in non_file_fields:
                val = row.get(fname)
                if val is not None:
                    meta[fname] = str(val) if not isinstance(val, str) else val
            result[rid] = meta
        return result

    def _validate_filters(self, collection: Any, filters: Dict[str, Any]) -> Optional[str]:
        if not filters:
            return None
        field_map = {
            f.get("name"): f
            for f in (collection.fields or [])
            if isinstance(f, dict)
        }
        for key in filters.keys():
            field = field_map.get(key)
            if not field or not field.get("filterable", False):
                return f"Unknown or non-filterable field '{key}' in filters"
        for key, value in filters.items():
            values = value if isinstance(value, list) else [value]
            for item in values:
                if isinstance(item, (dict, list, tuple, set)):
                    return f"Unsupported filter value for '{key}'"
        return None

