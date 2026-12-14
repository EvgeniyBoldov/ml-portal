from __future__ import annotations

import asyncio
import httpx
import json
import mimetypes
import zipfile
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any, Awaitable, Callable, Optional
from uuid import uuid4

from app.core.config import get_settings
from app.services.extraction_limits import ExtractionLimitError, ExtractionLimits, check_text_length, local_text_limit
from app.services.extractors import ExtractResult, ExtractorRegistry


TEXT_EXTENSIONS = {
    "txt", "md", "py", "log", "json", "yaml", "yml", "xml", "html", "htm", "sql", "csv", "tsv"
}
TABLE_EXTENSIONS = {"csv", "tsv", "xlsx"}
IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "tif", "tiff", "bmp", "webp"}
DOCLING_EXTENSIONS = {
    "pdf", "docx", "pptx", "xlsx", "html", "htm", "md", "txt", "csv",
    "png", "jpg", "jpeg", "tif", "tiff", "bmp", "webp",
}


@dataclass(frozen=True)
class ExtractionRequest:
    payload: bytes
    filename: str
    content_type: Optional[str] = None
    profile: str = "chat_preview"
    max_chars: int | None = None
    max_bytes: int = 8 * 1024 * 1024
    observer: Optional[Callable[[str, dict[str, Any]], Awaitable[None]]] = None


@dataclass
class ExtractionOutput:
    text: str
    content_kind: str
    parser: str
    meta: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    truncated: bool = False
    table: Optional[dict[str, Any]] = None


class DocumentExtractionService:
    """Shared Docling-first extraction facade for chat and RAG ingestion."""

    async def extract(self, request: ExtractionRequest) -> ExtractionOutput:
        started_at = asyncio.get_running_loop().time()

        async def observe(stage: str, **payload: Any) -> None:
            if request.observer is not None:
                await request.observer(stage, payload)

        await observe(
            "started", filename=request.filename, profile=request.profile,
            size_bytes=len(request.payload), content_type=request.content_type,
        )
        try:
            if len(request.payload) > request.max_bytes:
                raise ExtractionLimitError(f"File exceeds extraction limit of {request.max_bytes} bytes")
            if request.profile not in {"chat_preview", "rag_ingest"}:
                raise ValueError(f"Unsupported extraction profile: {request.profile}")

            limits = ExtractionLimits.from_settings(get_settings())
            detected = await asyncio.to_thread(
                self.detect_format, request.payload, filename=request.filename,
                content_type=request.content_type, limits=limits,
            )
            if detected is None:
                output = ExtractionOutput(
                    text="", content_kind="binary", parser="unsupported",
                    warnings=["File format is not supported for text extraction"],
                )
                await observe("completed", parser=output.parser, content_kind=output.content_kind,
                              warnings=output.warnings, duration_ms=int((asyncio.get_running_loop().time() - started_at) * 1000))
                return output

            ext = detected.rsplit(".", 1)[-1].lower() if "." in detected else ""
            page_count = await asyncio.to_thread(self._check_pages, request.payload, ext, limits.max_pages)
            hard_chars = limits.max_chars
            if request.profile == "rag_ingest" and request.max_chars is not None:
                hard_chars = min(hard_chars, request.max_chars)
            docling_error: Optional[str] = None
            result: ExtractResult
            if ext in DOCLING_EXTENSIONS:
                try:
                    result = await self._extract_docling(request, detected)
                except ExtractionLimitError:
                    raise
                except Exception as exc:
                    docling_error = f"Docling conversion failed; used local extractor ({type(exc).__name__})"
                    result = await self._run_fallback(request, detected, hard_chars)
            else:
                result = await self._run_fallback(request, detected, hard_chars)
            warnings = list(result.warnings)
            if docling_error:
                warnings.append(docling_error)
            if request.profile == "rag_ingest" and result.meta.get("source_complete") is False:
                raise ValueError("Extraction was incomplete; refusing to index a partial document")
            text = result.text or ""
            if request.profile != "rag_ingest":
                result.meta.pop("page_spans", None)
            elif result.kind == "docling" and ext == "pdf":
                pages = result.meta.get("page_spans", [])
                if page_count != len(pages):
                    result.meta.pop("page_spans", None)
            check_text_length(len(text), hard_chars)
            preview_chars = request.max_chars if request.max_chars is not None else 32_000
            truncated = request.profile == "chat_preview" and len(text) > preview_chars
            if truncated:
                text = text[:preview_chars]
                warnings.append(f"Preview truncated to {preview_chars} characters")

            content_kind = "table" if ext in TABLE_EXTENSIONS else "document"
            if ext in TEXT_EXTENSIONS and ext not in TABLE_EXTENSIONS:
                content_kind = "text"
            table = None
            if content_kind == "table":
                table = {"format": ext, "text_projection": text}

            output = ExtractionOutput(
                text=text, content_kind=content_kind, parser=result.kind,
                meta=dict(result.meta or {}), warnings=warnings, truncated=truncated, table=table,
            )
            await observe(
                "completed", parser=output.parser, content_kind=output.content_kind,
                truncated=output.truncated, warnings=output.warnings,
                output_chars=len(output.text), duration_ms=int((asyncio.get_running_loop().time() - started_at) * 1000),
            )
            return output
        except Exception as exc:
            await observe(
                "failed", error_code=type(exc).__name__,
                duration_ms=int((asyncio.get_running_loop().time() - started_at) * 1000),
            )
            raise

    @staticmethod
    async def _extract_docling(request: ExtractionRequest, filename: str) -> ExtractResult:
        settings = get_settings()
        content_type = (
            mimetypes.guess_type(filename)[0]
            or request.content_type
            or "application/octet-stream"
        )
        timeout = httpx.Timeout(settings.DOCLING_TIMEOUT_SECONDS)
        page_marker = None
        if request.profile == "rag_ingest" and filename.endswith(".pdf"):
            page_marker = f"PORTAL_PAGE_BREAK_{uuid4().hex}"
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream(
                "POST", f"{settings.DOCLING_URL.rstrip('/')}/v1/convert/file",
                files={"files": (filename, request.payload, content_type)},
                headers={"Accept-Encoding": "identity"},
                data={
                    "to_formats": "md",
                    "image_export_mode": "placeholder",
                    "do_ocr": "true",
                    "do_table_structure": "true",
                    "abort_on_error": "true",
                    **({"md_page_break_placeholder": page_marker} if page_marker else {}),
                },
            ) as response:
                if response.status_code == 413:
                    raise ExtractionLimitError("Document exceeds the Docling input size limit")
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ExtractionLimitError("Docling returned a compressed conversion response")
                body = bytearray()
                async for block in response.aiter_raw(chunk_size=64 * 1024):
                    if len(body) + len(block) > settings.DOCLING_MAX_RESPONSE_BYTES:
                        raise ExtractionLimitError(
                            f"Docling response exceeds the limit of {settings.DOCLING_MAX_RESPONSE_BYTES} bytes"
                        )
                    body.extend(block)
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError("Docling returned an invalid response")
        status = str(payload.get("status") or "").lower()
        document = payload.get("document")
        if status != "success" or not isinstance(document, dict):
            raise ValueError(f"Docling conversion status: {status or 'missing'}")
        text = str(document.get("md_content") or document.get("text_content") or "")
        if not text.strip():
            raise ValueError("Docling returned empty document content")
        warnings: list[str] = []
        meta: dict[str, Any] = {"docling_status": status, "source_complete": True}
        if page_marker:
            parts = text.split(page_marker)
            position = 0
            spans = []
            for number, part in enumerate(parts, start=1):
                end = position + len(part)
                spans.append({"kind": "page", "number": number, "start": position, "end": end})
                position = end
            text = "".join(parts)
            meta["page_spans"] = spans
        if isinstance(payload.get("processing_time"), (int, float)):
            meta["docling_processing_time"] = payload["processing_time"]
        return ExtractResult(text=text, kind="docling", meta=meta, warnings=warnings)

    async def _run_fallback(self, request: ExtractionRequest, filename: str, hard_chars: int) -> ExtractResult:
        def extract() -> ExtractResult:
            token = local_text_limit.set(hard_chars)
            try:
                return self._extract_fallback(request, filename)
            finally:
                local_text_limit.reset(token)

        return await asyncio.to_thread(extract)

    @staticmethod
    def _check_pages(payload: bytes, ext: str, limit: int) -> int | None:
        if ext == "pdf" and payload.startswith(b"%PDF-"):
            from pypdf import PdfReader
            from pypdf.errors import PyPdfError

            # An unsupported or damaged page tree can still be interpreted by Docling.
            try:
                count = len(PdfReader(BytesIO(payload)).pages)
            except (PyPdfError, ValueError, OSError, RecursionError):
                return
            if count > limit:
                raise ExtractionLimitError(f"PDF exceeds the limit of {limit} pages")
            return count
        elif ext in IMAGE_EXTENSIONS:
            from PIL import Image, UnidentifiedImageError

            try:
                with Image.open(BytesIO(payload)) as image:
                    try:
                        image.seek(limit)
                    except EOFError:
                        return
                    raise ExtractionLimitError(f"Image exceeds the limit of {limit} frames")
            except Image.DecompressionBombError as exc:
                raise ExtractionLimitError("Image exceeds the pixel limit") from exc
            except (UnidentifiedImageError, OSError):
                return

    @staticmethod
    def _extract_fallback(request: ExtractionRequest, filename: str) -> ExtractResult:
        extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if extension not in set(ExtractorRegistry.supported_extensions()) | TEXT_EXTENSIONS:
            return ExtractResult(
                text="", kind="unsupported", warnings=[
                    f"Docling is unavailable and no local extractor supports .{extension or 'unknown'}"
                ],
            )
        return ExtractorRegistry.extract(request.payload, filename)

    @classmethod
    def detect_format(
        cls,
        payload: bytes,
        *,
        filename: str,
        content_type: Optional[str] = None,
        limits: ExtractionLimits | None = None,
    ) -> Optional[str]:
        """Return a parser-friendly filename after signature/MIME detection."""
        lower_name = str(filename or "file").lower()
        ext = lower_name.rsplit(".", 1)[-1] if "." in lower_name else ""

        if payload.startswith(b"%PDF-"):
            return cls._with_extension(lower_name, "pdf")
        if payload.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
            return cls._with_extension(lower_name, "doc")
        if zipfile.is_zipfile(BytesIO(payload)):
            with zipfile.ZipFile(BytesIO(payload)) as archive:
                members = archive.infolist()
                if limits is not None:
                    if len(members) > limits.max_archive_entries:
                        raise ExtractionLimitError(f"Document archive exceeds the limit of {limits.max_archive_entries} entries")
                    if sum(item.file_size for item in members) > limits.max_expanded_bytes:
                        raise ExtractionLimitError(f"Expanded document archive exceeds the limit of {limits.max_expanded_bytes} bytes")
                names = {item.filename for item in members}
                if "word/document.xml" in names:
                    return cls._with_extension(lower_name, "docx")
                if "xl/workbook.xml" in names:
                    return cls._with_extension(lower_name, "xlsx")
                if "ppt/presentation.xml" in names:
                    if limits is not None and sum(name.startswith("ppt/slides/slide") and name.endswith(".xml")
                                                  for name in names) > limits.max_pages:
                        raise ExtractionLimitError(f"Presentation exceeds the limit of {limits.max_pages} slides")
                    return cls._with_extension(lower_name, "pptx")

        normalized_mime = str(content_type or "").split(";", 1)[0].strip().lower()
        mime_ext = mimetypes.guess_extension(normalized_mime or "") or ""
        mime_ext = mime_ext.lstrip(".")
        if mime_ext in {
            "doc", "docx", "pdf", "xlsx", "csv", "txt", "pptx", "html", "htm", "md",
            "png", "jpg", "jpeg", "tif", "tiff", "bmp", "webp",
        }:
            ext = mime_ext

        if ext in set(ExtractorRegistry.supported_extensions()) | TEXT_EXTENSIONS | DOCLING_EXTENSIONS:
            return cls._with_extension(lower_name, ext)

        # Content sniffing fallback for extensionless UTF-8 text.  NUL bytes
        # deliberately reject the guess so arbitrary binaries are not sent
        # through a text parser.
        if normalized_mime.startswith("text/"):
            return cls._with_extension(lower_name, ext or "txt")
        if not ext and b"\x00" not in payload:
            try:
                payload.decode("utf-8")
            except UnicodeDecodeError:
                pass
            else:
                return cls._with_extension(lower_name, "txt")
        return None

    @staticmethod
    def _with_extension(filename: str, extension: str) -> str:
        stem = filename.rsplit("/", 1)[-1]
        if "." in stem:
            stem = stem.rsplit(".", 1)[0]
        return f"{stem}.{extension}"
