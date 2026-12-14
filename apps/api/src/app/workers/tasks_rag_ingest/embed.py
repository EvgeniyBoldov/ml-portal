from __future__ import annotations

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from datetime import datetime, timezone
from typing import Dict, Any

from celery import Task
from app.adapters.s3_client import s3_manager
from app.celery_app import app as celery_app
from app.core.logging import get_logger
from app.repositories.rag_ingest_repos import AsyncSourceRepository, AsyncEmbStatusRepository
from app.storage.paths import get_embeddings_path
from app.services.bounded_embeddings import embed_texts_bounded
from app.services.document_artifacts import get_document_artifact_key, normalize_document_source_meta
from app.services.document_source_metadata_service import DocumentSourceMetadataService
from app.services.outbox_helper import emit_embed_progress
from app.workers.tasks_rag_ingest.error_utils import notify_embed_error
from app.workers.tasks_rag_ingest.jsonl import JsonlWriter, iter_jsonl, iter_jsonl_batches
from app.workers.tasks_rag_ingest.stage_context import IngestStageContext, run_stage
from app.workers.tasks_rag_ingest.stage_results import ChunkResult, EmbedResult

logger = get_logger(__name__)


@celery_app.task(
    queue="ingest.embed",
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def embed_chunks_model(
    self: Task, chunk_result: Dict[str, Any], tenant_id: str, model_alias: str = "all-MiniLM-L6-v2",
    run_id: str | None = None, generation: int | None = None,
) -> Dict[str, Any]:
    """
    Generate embeddings for chunks using specified model.

    Flow:
    1. Read chunks from S3 (chunks.jsonl)
    2. Generate embeddings in batches
    3. Write embeddings to S3 (embeddings.jsonl)
    4. Return EmbedResult for index stage
    """
    prev = ChunkResult.from_dict(chunk_result) if isinstance(chunk_result, dict) and "source_id" in chunk_result else None
    source_id = prev.source_id if prev else str(chunk_result)
    chunks_key = prev.chunks_key if prev else None

    stage_name = f"embed.{model_alias}"

    async def _execute(ctx: IngestStageContext) -> EmbedResult:
        # Lock to prevent duplicate embedding of the same model/doc
        lock_key = f"lock:embed:{source_id}:{model_alias}"

        # Celery's soft task limit is 55 minutes; keep the lease alive beyond
        # that bound so context exit cannot turn completed work into failure.
        async with ctx.redis.lock(lock_key, timeout=60 * 60, blocking_timeout=5):
            # 1. Mark processing
            await ctx.set_processing()

            source_repo = AsyncSourceRepository(ctx.session, ctx.tenant_id)
            emb_status_repo = AsyncEmbStatusRepository(ctx.session, ctx.tenant_id)

            source = await source_repo.get_by_id(ctx.source_id)
            if not source:
                raise ValueError(f"Source {source_id} not found")

            from app.services.vector_index_service import VectorIndexService
            target = await VectorIndexService(ctx.session).resolve("embedding", model_alias)
            await ctx.session.commit()
            embedding_service = target.embedding_service
            model_info = await asyncio.to_thread(embedding_service.get_model_info)

            normalized_meta = normalize_document_source_meta(source.meta)
            resolved_chunks_key = chunks_key or get_document_artifact_key(normalized_meta, "chunks")
            if not resolved_chunks_key:
                raise ValueError(f"No chunks_key provided for source {source_id}")
            max_tokens = int(getattr(model_info, "max_tokens", 0) or 0)
            if max_tokens <= 0:
                raise ValueError(f"Embedding token limit is unknown for {model_alias}")

            processed_count = 0
            with TemporaryDirectory(prefix="rag-embed-") as directory:
                chunks_path = str(Path(directory) / "chunks.jsonl")
                embeddings_path = str(Path(directory) / "embeddings.jsonl")
                if not await s3_manager.download_file(ctx.settings.S3_BUCKET_RAG, resolved_chunks_key, chunks_path):
                    raise IOError(f"Failed to download chunks artifact {resolved_chunks_key}")
                chunk_count = sum(1 for _ in iter_jsonl(chunks_path))
                if not chunk_count:
                    raise ValueError(f"No chunks found in file for {source_id}")

                await ctx.lock_current_attempt()
                await emb_status_repo.create_or_update(
                    source_id=ctx.source_id, model_alias=model_alias,
                    total_count=chunk_count, model_version=model_info.version,
                )
                await ctx.session.commit()

                with open(embeddings_path, "wb") as file:
                    output = JsonlWriter(file)
                    for chunks in iter_jsonl_batches(chunks_path, 32):
                        await ctx.lock_current_attempt()
                        await ctx.session.commit()
                        texts = [str(chunk.get("text", "") or "") for chunk in chunks]
                        vectors = await asyncio.to_thread(embed_texts_bounded, embedding_service, texts)
                        for chunk, vector in zip(chunks, vectors, strict=True):
                            output.write({
                                "chunk_id": chunk["chunk_id"], "vector": vector,
                                "embedding_fingerprint": target.fingerprint, "chunks_key": resolved_chunks_key,
                                "index": chunk.get("index", 0),
                            })
                        processed_count = output.count
                        await ctx.lock_current_attempt()
                        await emb_status_repo.update_done_count(ctx.source_id, model_alias, processed_count)
                        await emit_embed_progress(
                            ctx.session, ctx.repo_factory, ctx.source_id, model_alias,
                            done=processed_count, total=chunk_count, last_error=None,
                        )
                        await ctx.session.commit()

                embeddings_key = get_embeddings_path(ctx.tenant_id, ctx.source_id, model_alias, output.checksum, "v1", 0)
                await ctx.s3_put_jsonl(embeddings_key, embeddings_path)

            # Publish against current metadata. Different model branches may
            # finish concurrently and must retain each other's artifact keys.
            await ctx.lock_current_attempt()
            published = await DocumentSourceMetadataService(ctx.session).publish_embedding_artifact(
                ctx.source_id,
                ctx.tenant_id,
                model_alias,
                {
                "key": embeddings_key,
                "chunks_key": resolved_chunks_key,
                "embedding_fingerprint": target.fingerprint,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                },
            )
            if published is None:
                raise ValueError(f"Source {source_id} disappeared before embedding artifact publication")

            # 7. Complete
            duration = ctx.elapsed_sec
            await ctx.set_completed(metrics={
                "vectors": processed_count,
                "model_version": model_info.version,
                "dimensions": model_info.dimensions,
                "max_tokens": max_tokens,
                "embedding_fingerprint": target.fingerprint,
                "duration_sec": duration,
                "vectors_per_sec": round(processed_count / duration, 1) if duration > 0 else 0,
            })

            await ctx.save_idempotency(
                {"status": "completed", "embeddings_key": embeddings_key, "count": processed_count, "model_version": model_info.version, "embedding_fingerprint": target.fingerprint, "chunks_key": resolved_chunks_key},
                model_alias=model_alias,
            )

            return EmbedResult(
                source_id=source_id,
                model_alias=model_alias,
                embeddings_key=embeddings_key,
                count=processed_count,
            )

    async def _error_notify(src_id: str, t_id: str, _stage: str, exc: Exception) -> None:
        await notify_embed_error(src_id, t_id, model_alias, exc)

    return run_stage(
        stage_name=stage_name,
        source_id=source_id,
        tenant_id=tenant_id,
        celery_task=self,
        execute_fn=_execute,
        error_notify_fn=_error_notify,
        run_id=run_id,
        generation=generation,
    )
