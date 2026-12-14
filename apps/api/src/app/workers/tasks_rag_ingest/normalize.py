from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Dict, Any

from celery import Task
from app.celery_app import app as celery_app
from app.core.logging import get_logger
from app.repositories.rag_ingest_repos import AsyncSourceRepository
from app.services.document_artifacts import (
    get_document_artifact,
    normalize_document_source_meta,
)
from app.services.document_locations import markdown_tables
from app.services.document_source_metadata_service import DocumentSourceMetadataService
from app.services.extraction_limits import check_text_length
from app.storage.paths import get_canonical_path, calculate_text_checksum
from app.workers.tasks_rag_ingest.stage_context import IngestStageContext, run_stage
from app.workers.tasks_rag_ingest.stage_results import ExtractResult, NormalizeResult

logger = get_logger(__name__)


NORMALIZATION_VERSION = "preserve-layout-v3"
_CONTROL_CHARACTERS = dict.fromkeys([*range(9), 11, *range(14, 32), *range(127, 160)])


def _normalize_lines(text: str) -> str:
    return (text.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n\n")
            .translate(_CONTROL_CHARACTERS))


def smart_normalize(text: str) -> str:
    """Standardize line endings and remove controls while preserving layout."""
    return _normalize_lines(text).strip("\n")


def normalize_with_pages(text: str, pages: list[dict]) -> tuple[str, list[dict]]:
    # Map explicit page boundaries in a single pass. Compatibility text is
    # kept separately from locations, so legacy readers can keep using it.
    parts = []
    spans = []
    position = offset = 0
    for page in pages:
        start, end = page["start"], page["end"]
        if not position <= start <= end <= len(text):
            return smart_normalize(text), []
        gap, content = _normalize_lines(text[position:start]), _normalize_lines(text[start:end])
        parts.extend((gap, content))
        start_normalized = offset + len(gap)
        offset = start_normalized + len(content)
        spans.append({**page, "start": start_normalized, "end": offset})
        position = end
    parts.append(_normalize_lines(text[position:]))
    full = "".join(parts)
    trimmed = full.strip("\n")
    leading = len(full) - len(full.lstrip("\n"))
    adjusted = []
    for span in spans:
        start, end = max(0, span["start"] - leading), min(len(trimmed), span["end"] - leading)
        if start < end:
            adjusted.append({**span, "start": start, "end": end})
    return trimmed, adjusted


@celery_app.task(
    queue="ingest.normalize",
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def normalize_document(
    self: Task, extract_result: Dict[str, Any], tenant_id: str, run_id: str | None = None, generation: int | None = None,
) -> Dict[str, Any]:
    """
    Normalize text and convert to canonical format.

    Flow:
    1. Read extracted raw text from S3
    2. Normalize text (cleanup, unicode fix)
    3. Create canonical document structure (JSON)
    4. Upload canonical document to S3
    5. Return NormalizeResult for chunk stage
    """
    prev = ExtractResult.from_dict(extract_result) if isinstance(extract_result, dict) and "source_id" in extract_result else None
    source_id = prev.source_id if prev else str(extract_result)
    extracted_key = prev.extracted_key if prev else None

    async def _execute(ctx: IngestStageContext) -> NormalizeResult:
        # 1. Mark processing
        await ctx.set_processing()

        source_repo = AsyncSourceRepository(ctx.session, ctx.tenant_id)
        source = await source_repo.get_by_id(ctx.source_id)
        if not source:
            raise ValueError(f"Source {source_id} not found")

        if not extracted_key:
            raise ValueError(f"No extracted_key provided for source {source_id}")
        max_chars = ctx.settings.DOCUMENT_EXTRACT_MAX_CHARS
        cached = await ctx.check_idempotency(s3_key_field="canonical_key")
        if (cached and cached.get("extracted_key") == extracted_key
                and cached.get("normalization_version") == NORMALIZATION_VERSION
                and cached.get("max_chars") == max_chars):
            logger.info(f"Normalize cached for {source_id}")
            await ctx.set_completed(metrics={"status": "already_processed", "cached": True})
            return NormalizeResult(source_id=source_id, canonical_key=cached["canonical_key"])

        await ctx.session.commit()
        raw_text = (await ctx.s3_get(extracted_key, max_bytes=4 * max_chars)).decode("utf-8")
        check_text_length(len(raw_text), max_chars)

        # 4. Normalize
        source_meta = normalize_document_source_meta(source.meta)
        extracted = get_document_artifact(source_meta, "extracted")
        pages = extracted.get("page_spans", []) if extracted.get("key") == extracted_key else []
        normalized_text, page_spans = normalize_with_pages(raw_text, pages)
        locations = page_spans + markdown_tables(normalized_text)
        check_text_length(len(normalized_text), max_chars)
        if not normalized_text.strip():
            raise ValueError(f"Text became empty after normalization for {source_id}")

        document_meta = source_meta.get("document", {})

        # 5. Create Canonical Document
        canonical_doc = {
            "text": normalized_text,
            "locations": locations,
            "metadata": {
                "source_id": source_id,
                "tenant_id": ctx.tenant_id_str,
                "filename": document_meta.get("filename"),
                "title": document_meta.get("title"),
                "language": document_meta.get("language", "en"),
                "created_at": datetime.now(timezone.utc).isoformat(),
                "original_size": len(raw_text),
                "normalized_size": len(normalized_text),
            },
        }

        canonical_content = json.dumps(canonical_doc, ensure_ascii=False)

        # 6. Upload Canonical
        content_checksum = calculate_text_checksum(normalized_text)
        artifact_checksum = content_checksum
        if locations:
            artifact_checksum = calculate_text_checksum(json.dumps([content_checksum, locations]))
        canonical_key = get_canonical_path(ctx.tenant_id, ctx.source_id, artifact_checksum)

        await ctx.session.commit()
        await ctx.s3_put(
            key=canonical_key,
            content=canonical_content.encode("utf-8"),
            content_type="application/json",
        )

        # 6.1. Persist canonical artifact on Source and RAGDocument
        await ctx.lock_current_attempt()
        published = await DocumentSourceMetadataService(ctx.session).publish_canonical_artifact(
            ctx.source_id,
            ctx.tenant_id,
            {
                "key": canonical_key,
                "content_type": "application/json",
                "checksum": content_checksum,
                "size_bytes": len(canonical_content.encode("utf-8")),
                "format": "canonical_document_v1",
                "normalization_version": NORMALIZATION_VERSION,
                "extracted_key": extracted_key,
            },
            canonical_key,
        )
        if published is None:
            raise ValueError(f"Source {source_id} disappeared before canonical artifact publication")

        # 7. Complete
        await ctx.set_completed(metrics={
            "original_size": len(raw_text),
            "normalized_size": len(normalized_text),
            "reduction_ratio": round(1 - (len(normalized_text) / len(raw_text) if raw_text else 0), 2),
            "duration_sec": ctx.elapsed_sec,
        })
        await ctx.save_idempotency({
            "status": "completed",
            "canonical_key": canonical_key,
            "normalization_version": NORMALIZATION_VERSION,
            "max_chars": max_chars,
            "extracted_key": extracted_key,
            "checksum": content_checksum,
        })

        return NormalizeResult(source_id=source_id, canonical_key=canonical_key)

    return run_stage(
        stage_name="normalize",
        source_id=source_id,
        tenant_id=tenant_id,
        celery_task=self,
        execute_fn=_execute,
        run_id=run_id,
        generation=generation,
    )
