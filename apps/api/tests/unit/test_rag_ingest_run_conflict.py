from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.core.exceptions import ConflictError
from app.services.rag_ingest_run_service import RAGIngestRunService


@pytest.mark.asyncio
async def test_reindex_leaves_currently_running_generation_intact():
    document_id, tenant_id = uuid4(), uuid4()
    document = SimpleNamespace(ingest_generation=7)
    session = SimpleNamespace(scalar=AsyncMock(side_effect=[document, uuid4()]), add=Mock())
    service = RAGIngestRunService(session, SimpleNamespace(tenant_id=tenant_id), None)

    with pytest.raises(ConflictError, match="already has a queued or running ingest"):
        await service.create(document_id, trigger="reindex", target_models=["another-model"])

    assert document.ingest_generation == 7
    session.add.assert_not_called()
    lock, check = [call.args[0].compile(dialect=postgresql.dialect()) for call in session.scalar.await_args_list]
    assert "FOR UPDATE" in str(lock)
    assert 7 in check.params.values()
    assert ["queued", "running"] in check.params.values()
