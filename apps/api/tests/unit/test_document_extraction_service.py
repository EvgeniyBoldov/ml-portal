from __future__ import annotations

import pytest

from app.services.document_extraction_service import (
    DocumentExtractionService,
    ExtractionRequest,
)
from app.services.extractors import ExtractResult


def test_detect_format_prefers_pdf_signature_over_filename() -> None:
    detected = DocumentExtractionService.detect_format(
        b"%PDF-1.7\n", filename="report.txt", content_type="text/plain"
    )
    assert detected.endswith(".pdf")


def test_detect_format_uses_declared_text_mime_for_unknown_extension() -> None:
    detected = DocumentExtractionService.detect_format(
        b"hello", filename="report.unknown", content_type="text/plain"
    )
    assert detected.endswith(".txt")


def test_detect_format_rejects_unknown_binary() -> None:
    detected = DocumentExtractionService.detect_format(
        b"\x00\x01\x02\xff", filename="payload.unknown", content_type="application/octet-stream"
    )
    assert detected is None


async def docling_offline(*_):
    raise ConnectionError("isolated local parser test")


@pytest.mark.asyncio
async def test_chat_preview_is_bounded(monkeypatch) -> None:
    monkeypatch.setattr(DocumentExtractionService, "_extract_docling", staticmethod(docling_offline))
    result = await DocumentExtractionService().extract(
        ExtractionRequest(
            payload=b"abcdef",
            filename="sample.txt",
            profile="chat_preview",
            max_chars=3,
        )
    )
    assert result.text == "abc"
    assert result.truncated is True
    assert result.content_kind == "text"


@pytest.mark.asyncio
async def test_unknown_binary_returns_safe_metadata() -> None:
    result = await DocumentExtractionService().extract(
        ExtractionRequest(
            payload=b"\x00\x01\x02",
            filename="sample.bin",
            content_type="application/octet-stream",
        )
    )
    assert result.content_kind == "binary"
    assert result.text == ""
    assert result.parser == "unsupported"


@pytest.mark.asyncio
async def test_extraction_observer_gets_terminal_summary(monkeypatch) -> None:
    monkeypatch.setattr(DocumentExtractionService, "_extract_docling", staticmethod(docling_offline))
    events: list[tuple[str, dict]] = []

    async def observe(stage: str, payload: dict) -> None:
        events.append((stage, payload))

    await DocumentExtractionService().extract(
        ExtractionRequest(payload=b"hello", filename="sample.txt", observer=observe)
    )

    assert [stage for stage, _ in events] == ["started", "completed"]
    assert events[-1][1]["parser"] in {"docling", "txt(ascii)"}


@pytest.mark.asyncio
async def test_docling_is_primary_extractor(monkeypatch: pytest.MonkeyPatch) -> None:
    async def docling(_request: ExtractionRequest, _filename: str) -> ExtractResult:
        return ExtractResult(text="# Parsed by Docling", kind="docling")

    def fallback(_request: ExtractionRequest, _filename: str) -> ExtractResult:
        raise AssertionError("local extractor should not run after successful Docling conversion")

    monkeypatch.setattr(DocumentExtractionService, "_extract_docling", staticmethod(docling))
    monkeypatch.setattr(DocumentExtractionService, "_extract_fallback", staticmethod(fallback))
    result = await DocumentExtractionService().extract(
        ExtractionRequest(payload=b"file", filename="sample.pdf")
    )
    assert result.text == "# Parsed by Docling"
    assert result.parser == "docling"


@pytest.mark.asyncio
async def test_local_extractor_is_used_when_docling_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def docling(_request: ExtractionRequest, _filename: str) -> ExtractResult:
        raise TimeoutError("Docling did not respond")

    monkeypatch.setattr(DocumentExtractionService, "_extract_docling", staticmethod(docling))
    result = await DocumentExtractionService().extract(
        ExtractionRequest(payload=b"hello", filename="sample.txt")
    )
    assert result.text == "hello"
    assert result.parser == "txt(ascii)"
    assert any("Docling conversion failed" in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_unsupported_format_does_not_decode_binary_as_text_after_docling_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def docling(_request: ExtractionRequest, _filename: str) -> ExtractResult:
        raise ConnectionError("Docling unavailable")

    monkeypatch.setattr(DocumentExtractionService, "_extract_docling", staticmethod(docling))
    result = await DocumentExtractionService().extract(
        ExtractionRequest(payload=b"\x00\x01", filename="slide.pptx")
    )
    assert result.text == ""
    assert result.parser == "unsupported"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'limits,members,reason',
    [
        ({'DOCUMENT_EXTRACT_MAX_EXPANDED_BYTES': 128}, {'word/document.xml': 'x' * 512}, 'limit of 128 bytes'),
        ({'DOCUMENT_EXTRACT_MAX_ARCHIVE_ENTRIES': 1}, {'word/document.xml': 'x', 'word/styles.xml': 'x'}, 'entries'),
        ({'DOCUMENT_EXTRACT_MAX_PAGES': 1}, {'ppt/presentation.xml': 'x', 'ppt/slides/slide1.xml': 'x',
                                             'ppt/slides/slide2.xml': 'x'}, 'slides'),
    ],
)
async def test_archive_limits_apply_before_docling_and_local_parsers(monkeypatch, limits, members, reason):
    from io import BytesIO
    from zipfile import ZIP_DEFLATED, ZipFile

    from app.services import document_extraction_service as service
    from app.services.extraction_limits import ExtractionLimitError

    file = BytesIO()
    with ZipFile(file, 'w', compression=ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    settings = service.get_settings().model_copy(update=limits)
    monkeypatch.setattr(service, 'get_settings', lambda: settings)
    monkeypatch.setattr(DocumentExtractionService, '_extract_docling', _unexpected_parser)
    monkeypatch.setattr(DocumentExtractionService, '_extract_fallback', _unexpected_parser)

    with pytest.raises(ExtractionLimitError, match=reason):
        # The signature determines the budget even when the filename claims plain text.
        await DocumentExtractionService().extract(ExtractionRequest(payload=file.getvalue(), filename='archive.txt'))


def _unexpected_parser(*_, **__):
    pytest.fail('extraction started after rejecting the input')


@pytest.mark.asyncio
async def test_pdf_page_budget_rejects_before_docling(monkeypatch):
    from io import BytesIO

    from pypdf import PdfWriter

    from app.services import document_extraction_service as service
    from app.services.extraction_limits import ExtractionLimitError

    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.add_blank_page(100, 100)
    file = BytesIO()
    writer.write(file)
    settings = service.get_settings().model_copy(update={'DOCUMENT_EXTRACT_MAX_PAGES': 1})
    monkeypatch.setattr(service, 'get_settings', lambda: settings)
    monkeypatch.setattr(DocumentExtractionService, '_extract_docling', _unexpected_parser)

    with pytest.raises(ExtractionLimitError, match='1 pages'):
        await DocumentExtractionService().extract(ExtractionRequest(payload=file.getvalue(), filename='report.pdf'))


@pytest.mark.asyncio
async def test_docling_limit_is_terminal_and_does_not_start_local_fallback(monkeypatch):
    import httpx

    from app.services import document_extraction_service as service
    from app.services.extraction_limits import ExtractionLimitError

    class ResponseStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'x' * (64 * 1024)
            pytest.fail('the HTTP reader continued past the byte budget')

    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=ResponseStream())))
    monkeypatch.setattr(service.httpx, 'AsyncClient', lambda **_: client)
    settings = service.get_settings().model_copy(update={'DOCLING_MAX_RESPONSE_BYTES': 16})
    monkeypatch.setattr(service, 'get_settings', lambda: settings)
    monkeypatch.setattr(DocumentExtractionService, '_extract_fallback', _unexpected_parser)

    with pytest.raises(ExtractionLimitError, match='response exceeds the limit of 16 bytes'):
        await DocumentExtractionService().extract(ExtractionRequest(payload=b'hello', filename='report.txt'))


@pytest.mark.asyncio
async def test_local_docx_checks_text_budget_during_extraction(monkeypatch):
    from io import BytesIO

    from docx import Document

    from app.services.extraction_limits import ExtractionLimitError

    async def docling(*_):
        raise ConnectionError('standalone local test')

    document = Document()
    document.add_heading('Report', level=1)
    document.add_paragraph('a' * 80)
    payload = BytesIO()
    document.save(payload)
    monkeypatch.setattr(DocumentExtractionService, '_extract_docling', staticmethod(docling))

    with pytest.raises(ExtractionLimitError, match='32 characters'):
        await DocumentExtractionService().extract(ExtractionRequest(
            payload=payload.getvalue(), filename='report.docx', profile='rag_ingest', max_chars=32,
        ))


def test_normalization_preserves_markdown_indentation_and_tabular_columns():
    from app.workers.tasks_rag_ingest.normalize import smart_normalize

    raw = '# Heading\r\n\r\n```python\r\nif ready:\r\n    print("a  b")\r\n```\r\nA\tB\x00\r\n'
    assert smart_normalize(raw) == '# Heading\n\n```python\nif ready:\n    print("a  b")\n```\nA\tB'


@pytest.mark.asyncio
async def test_local_pdf_retains_text_and_completeness(monkeypatch):
    from io import BytesIO

    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(100, 100)
    page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({
        NameObject('/F1'): DictionaryObject({NameObject('/Type'): NameObject('/Font'),
            NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Helvetica')}),
    })})
    stream = DecodedStreamObject()
    stream.set_data(b'BT /F1 12 Tf 10 20 Td (Synthetic report) Tj ET')
    page.replace_contents(stream)
    pdf = BytesIO()
    writer.write(pdf)
    monkeypatch.setattr(DocumentExtractionService, '_extract_docling', staticmethod(docling_offline))
    result = await DocumentExtractionService().extract(ExtractionRequest(
        payload=pdf.getvalue(), filename='report.pdf', profile='rag_ingest',
    ))
    assert result.text.strip() == 'Synthetic report'
    assert result.meta == {'pages': 1, 'source_complete': True, 'page_spans': [
        {'kind': 'page', 'number': 1, 'start': 0, 'end': len(result.text)},
    ]}


@pytest.mark.asyncio
async def test_tiff_frame_limit_is_checked_before_ocr(monkeypatch):
    from io import BytesIO

    from PIL import Image

    from app.services import document_extraction_service as service
    from app.services.extraction_limits import ExtractionLimitError

    file = BytesIO()
    Image.new('L', (4, 4)).save(file, format='TIFF', save_all=True, append_images=[Image.new('L', (4, 4))])
    settings = service.get_settings().model_copy(update={'DOCUMENT_EXTRACT_MAX_PAGES': 1})
    monkeypatch.setattr(service, 'get_settings', lambda: settings)
    monkeypatch.setattr(DocumentExtractionService, '_extract_docling', _unexpected_parser)
    with pytest.raises(ExtractionLimitError, match='frames'):
        await DocumentExtractionService().extract(ExtractionRequest(payload=file.getvalue(), filename='report.tiff'))


@pytest.mark.asyncio
async def test_ingest_worker_reads_original_with_limit_even_with_legacy_cache(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from app.adapters.s3_client import ObjectSizeLimitExceeded
    from app.core.config import get_settings
    from app.services.document_artifacts import build_document_source_meta
    from app.workers.tasks_rag_ingest import extract as worker

    doc_id = uuid4()
    source = SimpleNamespace(meta=build_document_source_meta(
        filename='report.txt', title='Report', content_type='text/plain', size_bytes=42, original_key='original',
    ))
    ctx = SimpleNamespace(
        source_id=doc_id, tenant_id=uuid4(), settings=get_settings().model_copy(update={'UPLOAD_MAX_BYTES': 16}),
        session=SimpleNamespace(commit=AsyncMock()), set_processing=AsyncMock(), set_completed=AsyncMock(),
        check_idempotency=AsyncMock(return_value={'extracted_key': 'cached'}),
        s3_get=AsyncMock(side_effect=ObjectSizeLimitExceeded('too large')), s3_put=AsyncMock(),
    )
    monkeypatch.setattr(worker, 'AsyncSourceRepository', lambda *_: SimpleNamespace(get_by_id=AsyncMock(return_value=source)))
    monkeypatch.setattr(worker, 'run_stage', lambda **kwargs: kwargs['execute_fn'])
    execute = worker.extract_document.run(str(doc_id), str(ctx.tenant_id))

    with pytest.raises(ObjectSizeLimitExceeded):
        await execute(ctx)
    ctx.s3_get.assert_awaited_once_with('original', max_bytes=16)
    ctx.s3_put.assert_not_awaited()
    ctx.set_completed.assert_not_awaited()


@pytest.mark.asyncio
async def test_local_xlsx_does_not_expand_the_claimed_empty_grid(monkeypatch):
    from io import BytesIO
    from zipfile import ZipFile

    from openpyxl import Workbook

    original = BytesIO()
    book = Workbook()
    book.active['A1'] = 'Visible value'
    book.save(original)
    exaggerated = BytesIO()
    with ZipFile(original) as source, ZipFile(exaggerated, 'w') as target:
        for item in source.infolist():
            data = source.read(item)
            if item.filename == 'xl/worksheets/sheet1.xml':
                data = data.replace(b'<dimension ref="A1:A1"', b'<dimension ref="A1:XFD1048576"')
            target.writestr(item, data)
    monkeypatch.setattr(DocumentExtractionService, '_extract_docling', staticmethod(docling_offline))
    result = await DocumentExtractionService().extract(ExtractionRequest(
        payload=exaggerated.getvalue(), filename='report.xlsx', profile='rag_ingest', max_chars=64,
    ))
    assert result.text == '# Sheet: Sheet\nVisible value'
