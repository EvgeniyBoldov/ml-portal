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
    file = SimpleNamespace(filename="document.pdf", content_type="application/pdf",
                           read=AsyncMock(return_value=b"x" * size))
    upload_document = AsyncMock(side_effect=UploadValidationError("Unusable document"))
    monkeypatch.setattr(upload, "get_settings", lambda: SimpleNamespace(UPLOAD_MAX_BYTES=8))
    monkeypatch.setattr(upload, "get_redis_client", lambda: None)
    monkeypatch.setattr("app.services.rag_upload_service.RAGUploadService",
                        lambda **_: SimpleNamespace(upload_document=upload_document))

    with pytest.raises(HTTPException) as error:
        await upload.upload_rag_file(file, None, None, None, session,
                                     SimpleNamespace(id=uuid4()), SimpleNamespace(tenant_id=tenant_id))

    assert error.value.status_code == expected_status
    file.read.assert_awaited_once_with(9)
    if expected_status == 413:
        upload_document.assert_not_awaited()
    else:
        upload_document.assert_awaited_once()
