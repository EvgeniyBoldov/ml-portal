from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Dict, Tuple

from celery import Task
from sqlalchemy import select

from app.celery_app import app as celery_app
from app.core.logging import get_logger
from app.models.tenant import Tenants
from app.repositories.rag_ingest_repos import AsyncSourceRepository, AsyncChunkRepository
from app.schemas.common import ChunkProfile
from app.services.document_artifacts import normalize_document_source_meta
from app.services.document_locations import chunk_locations
from app.services.document_source_metadata_service import DocumentSourceMetadataService
from app.storage.paths import get_chunks_path
from app.workers.helpers import iter_chunks, create_chunk_payload, generate_chunk_id
from app.workers.tasks_rag_ingest.jsonl import JsonlWriter, iter_jsonl_batches
from app.workers.tasks_rag_ingest.stage_context import IngestStageContext, run_stage
from app.workers.tasks_rag_ingest.stage_results import NormalizeResult, ChunkResult

logger = get_logger(__name__)

# Defaults
_DEFAULT_PROFILE = ChunkProfile.BY_TOKENS
_DEFAULT_CHUNK_SIZE = 512
_DEFAULT_OVERLAP = 50

_PROFILE_MAP = {v.value: v for v in ChunkProfile}


async def _resolve_chunk_config(
    ctx: IngestStageContext, source: Any
) -> Tuple[ChunkProfile, int, int]:
    """
    Resolve chunk config with priority: source.meta > tenant settings > defaults.
    """
    meta = source.meta or {}

    # 1. Source-level override (per-document)
    src_profile = meta.get("chunk_strategy") or meta.get("chunk_profile")
    src_size = meta.get("chunk_size")
    src_overlap = meta.get("chunk_overlap")

    # 2. Tenant-level defaults
    result = await ctx.session.execute(
        select(Tenants).where(Tenants.id == ctx.tenant_id)
    )
    tenant = result.scalar_one_or_none()

    t_profile = tenant.chunk_profile if tenant else None
    t_size = tenant.chunk_size if tenant else None
    t_overlap = tenant.chunk_overlap if tenant else None

    # 3. Merge: source > tenant > hardcoded defaults
    profile_str = src_profile or t_profile
    if profile_str and profile_str not in _PROFILE_MAP:
        raise ValueError(f"Unsupported chunking profile: {profile_str}")
    profile = _PROFILE_MAP[profile_str] if profile_str else _DEFAULT_PROFILE
    chunk_size = src_size if src_size is not None else (t_size if t_size is not None else _DEFAULT_CHUNK_SIZE)
    overlap = src_overlap if src_overlap is not None else (t_overlap if t_overlap is not None else _DEFAULT_OVERLAP)

    logger.debug(
        f"Chunk config for {ctx.source_id}: profile={profile.value}, "
        f"size={chunk_size}, overlap={overlap} "
        f"(source={'yes' if src_profile else 'no'}, tenant={'yes' if t_profile else 'no'})"
    )

    return profile, chunk_size, overlap


@celery_app.task(
    queue="ingest.chunk",
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def chunk_document(
    self: Task, normalize_result: Dict[str, Any], tenant_id: str, run_id: str | None = None, generation: int | None = None,
) -> Dict[str, Any]:
    """
    Chunk document text.

    Flow:
    1. Read canonical document from S3
    2. Split text into chunks (smart chunking)
    3. Save chunks to Database (for management)
    4. Upload chunks dump to S3 (for efficient embedding iteration)
    5. Return ChunkResult for embed stage
    """
    prev = NormalizeResult.from_dict(normalize_result) if isinstance(normalize_result, dict) and "source_id" in normalize_result else None
    source_id = prev.source_id if prev else str(normalize_result)
    canonical_key = prev.canonical_key if prev else None

    async def _execute(ctx: IngestStageContext) -> ChunkResult:
        # 1. Mark processing
        await ctx.set_processing()

        source_repo = AsyncSourceRepository(ctx.session, ctx.tenant_id)
        source = await source_repo.get_by_id(ctx.source_id)
        if not source:
            raise ValueError(f"Source {source_id} not found")

        # 3. Read Canonical Document
        if not canonical_key:
            raise ValueError(f"No canonical_key provided for source {source_id}")

        await ctx.session.commit()
        canonical_doc = json.loads(await ctx.s3_get(canonical_key))
        text = canonical_doc.get("text", "")
        locations_by_kind = {}
        for location in canonical_doc.get("locations", []):
            locations_by_kind.setdefault(location["kind"], []).append(location)
        collection_meta = normalize_document_source_meta(source.meta).get("collection") or {}
        retrieval_fields = collection_meta.get("retrieval_fields") or {}
        retrieval_prefix = "\n".join(f"{key}: {value}" for key, value in retrieval_fields.items())

        if not text:
            raise ValueError(f"No text chunks were produced for {source_id}; refusing to continue to embedding")

        profile, chunk_size, overlap = await _resolve_chunk_config(ctx, source)
        await ctx.session.commit()
        total_chars = 0
        with TemporaryDirectory(prefix="rag-chunk-") as directory:
            path = str(Path(directory) / "chunks.jsonl")
            with open(path, "wb") as file:
                output = JsonlWriter(file)
                for index, chunk in enumerate(iter_chunks(text, profile=profile, chunk_size=chunk_size, overlap=overlap)):
                    chunk_id = generate_chunk_id(ctx.source_id, chunk["start_pos"], chunk["end_pos"])
                    chunk_text = f"{retrieval_prefix}\n\n{chunk['text']}" if retrieval_prefix else chunk["text"]
                    payload = create_chunk_payload(
                        tenant_id=ctx.tenant_id, document_id=ctx.source_id, chunk_id=chunk_id, text=chunk_text,
                        start_pos=chunk["start_pos"], end_pos=chunk["end_pos"], metadata=canonical_doc.get("metadata"),
                    )
                    locations = chunk_locations(locations_by_kind, chunk["start_pos"], chunk["end_pos"])
                    if locations:
                        payload["locations"] = locations
                        page = next((item["number"] for item in locations if item["kind"] == "page"), None)
                        if page is not None:
                            payload["page"] = page
                    payload["index"] = index
                    output.write(payload)
                    total_chars += len(chunk_text)
            if not output.count:
                raise ValueError(f"No text chunks were produced for {source_id}; refusing to continue to embedding")

            chunks_key = get_chunks_path(ctx.tenant_id, ctx.source_id, output.checksum)
            await ctx.s3_put_jsonl(chunks_key, path)

            # Publish artifact metadata and replace the canonical rows in one transaction.
            await ctx.lock_current_attempt()
            published = await DocumentSourceMetadataService(ctx.session).upsert_artifact(
                ctx.source_id, ctx.tenant_id, "chunks", {
                    "key": chunks_key, "content_type": "application/x-ndjson", "checksum": output.checksum,
                    "chunk_count": output.count,
                },
            )
            if published is None:
                raise ValueError(f"Source {source_id} disappeared before chunks publication")

            chunk_repo = AsyncChunkRepository(ctx.session, ctx.tenant_id)
            await chunk_repo.delete_by_document_id(ctx.source_id)
            for batch in iter_jsonl_batches(path, 500):
                await chunk_repo.create_batch(batch)

        await ctx.set_completed(metrics={
            "chunk_count": output.count,
            "strategy": str(profile),
            "avg_chunk_size": round(total_chars / output.count, 1),
            "duration_sec": ctx.elapsed_sec,
        })
        await ctx.save_idempotency({
            "status": "completed",
            "chunks_key": chunks_key,
            "chunk_count": output.count,
        })

        return ChunkResult(source_id=source_id, chunks_key=chunks_key, chunk_count=output.count)

    return run_stage(
        stage_name="chunk",
        source_id=source_id,
        tenant_id=tenant_id,
        celery_task=self,
        execute_fn=_execute,
        run_id=run_id,
        generation=generation,
    )
