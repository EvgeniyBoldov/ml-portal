from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api.v1.routers.rag import upload
from app.core.exceptions import UploadValidationError


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("size", "expected_status"),
    [(9, 413), (8, 422)],
)
async def test_upload_bounds_read_and_reports_input_errors(monkeypatch, size, expected_status):
    tenant_id = uuid4()
    tenant_result = Mock()
    tenant_result.scalar_one_or_none.return_value = tenant_id
    session = SimpleNamespace(execute=AsyncMock(return_value=tenant_result))
    stream = BytesIO(b"x" * size)
    file = SimpleNamespace(filename="document.pdf", content_type="application/pdf", file=stream,
                           read=AsyncMock(side_effect=stream.read), seek=AsyncMock(side_effect=stream.seek))
    upload_document = AsyncMock(side_effect=UploadValidationError("Unusable document"))
    monkeypatch.setattr(upload, "get_settings", lambda: SimpleNamespace(UPLOAD_MAX_BYTES=8))
    monkeypatch.setattr(upload, "get_redis_client", lambda: None)
    monkeypatch.setattr("app.services.rag_upload_service.RAGUploadService",
                        lambda **_: SimpleNamespace(upload_document=upload_document))

    with pytest.raises(HTTPException) as error:
        await upload.upload_rag_file(file, None, None, None, session,
                                     SimpleNamespace(id=uuid4()), SimpleNamespace(tenant_id=tenant_id))

    assert error.value.status_code == expected_status
    assert file.read.await_args_list[0].args == (9,)
    assert [call.args[0] for call in file.read.await_args_list] == ([9] if expected_status == 413 else [9, 1])
    if expected_status == 413:
        upload_document.assert_not_awaited()
    else:
        upload_document.assert_awaited_once()


@pytest.mark.asyncio
async def test_upload_replays_receipt_without_uploading_again(monkeypatch):
    tenant_id, user_id, document_id = uuid4(), uuid4(), uuid4()
    session = SimpleNamespace(execute=AsyncMock(return_value=Mock(scalar_one_or_none=lambda: tenant_id)))
    stream = BytesIO(b"report")
    file = SimpleNamespace(filename="report.txt", content_type="text/plain", file=stream,
                           read=AsyncMock(side_effect=stream.read), seek=AsyncMock(side_effect=stream.seek))
    response = {"id": str(document_id), "status": "uploaded"}
    reserve = AsyncMock(return_value=SimpleNamespace(response=response))
    upload_document = AsyncMock()
    monkeypatch.setattr(upload, "reserve_upload", reserve)
    monkeypatch.setattr("app.services.rag_upload_service.RAGUploadService",
                        lambda **_: SimpleNamespace(upload_document=upload_document))
    result = await upload.upload_rag_file(file, None, None, None, session, SimpleNamespace(id=user_id),
                                          SimpleNamespace(tenant_id=tenant_id), idempotency_key="retry")

    assert result == response
    assert reserve.await_args.args == (session, "retry")
    assert reserve.await_args.kwargs["request"]["filename"] == "report.txt"
    upload_document.assert_not_awaited()
