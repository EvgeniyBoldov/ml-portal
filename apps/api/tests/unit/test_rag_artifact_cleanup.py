from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.models.rag_ingest import RAGArtifactCleanup
from app.services.rag_artifact_cleanup import enqueue_artifact_cleanup
from app.services.vector_index_service import physical_index_name
from app.workers.tasks_rag_ingest import cleanup


@pytest.mark.asyncio
async def test_command_snapshots_shared_collection_targets_and_historical_keys():
    document = SimpleNamespace(id=uuid4(), tenant_id=uuid4(), s3_key_raw=None, s3_key_processed="canonical")
    source = SimpleNamespace(tenant_id=uuid4(), meta={
        "s3_key": "legacy-original",
        "qdrant_collection_name": "previous-qdrant-base",
        "embedding_artifacts": {"e": {"key": "legacy-vectors"}},
    })
    session = AsyncMock()
    session.get.return_value = source
    session.scalars.return_value = Mock(all=Mock(return_value=["shared-a", "shared-b"]))

    assert await enqueue_artifact_cleanup(session, document) is source

    select_sql = str(session.scalars.await_args.args[0])
    assert "document_collection_memberships.source_id" in select_sql
    assert "tenant_id" not in select_sql
    insert = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    plan = insert.params["payload"]
    assert plan["keys"] == ["canonical", "legacy-original", "legacy-vectors"]
    assert set(plan["vector_bases"]) >= {"shared-a", "shared-b", "previous-qdrant-base"}
    assert set(plan["prefixes"]) == {f"{tenant_id}/{document.id}/" for tenant_id in (source.tenant_id, document.tenant_id)}
    assert "ON CONFLICT (document_id) DO NOTHING" in str(insert)
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_cleanup_retries_after_storage_failures_then_completes(monkeypatch):
    command = RAGArtifactCleanup(
        document_id=uuid4(), attempts=0, status="pending",
        payload={"bucket": "rag", "keys": ["raw"], "prefixes": ["doc/"],
                 "vector_bases": ["shared"], "legacy_tenants": []},
    )
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.scalar.return_value = command
    session.get.return_value = None
    original = AsyncMock(return_value=True)
    folder = AsyncMock(side_effect=[False, True, True])
    current_index = physical_index_name("shared", "current")
    old_index = physical_index_name("shared", "old")
    store = SimpleNamespace(
        collection_names=AsyncMock(return_value=["private", "shared", current_index, old_index]),
        get_client=AsyncMock(return_value=SimpleNamespace(close=AsyncMock())),
        delete_by_filter=AsyncMock(side_effect=[OSError("Qdrant offline"), None, None, None]),
    )
    monkeypatch.setattr(cleanup, "get_worker_session", lambda: session)
    monkeypatch.setattr(cleanup, "s3_manager", SimpleNamespace(delete_object=original, delete_folder=folder))
    monkeypatch.setattr(cleanup, "QdrantVectorStore", lambda: store)

    assert await cleanup._process_cleanup()
    assert command.status == "pending"
    assert command.available_at > datetime.now(timezone.utc)
    store.delete_by_filter.assert_not_awaited()

    assert await cleanup._process_cleanup()
    assert command.status == "pending"
    assert command.last_error == "Qdrant offline"

    assert await cleanup._process_cleanup()
    assert command.status == "completed"
    assert command.last_error is None
    assert command.attempts == 3
    assert {call.args[0] for call in store.delete_by_filter.await_args_list} == {"shared", current_index, old_index}
    assert all(call.args[1] == {"source_id": str(command.document_id)}
               for call in store.delete_by_filter.await_args_list)
    assert session.commit.await_count == 3


@pytest.mark.asyncio
async def test_cleanup_cancels_if_document_exists(monkeypatch):
    command = RAGArtifactCleanup(document_id=uuid4(), attempts=0, status="pending")
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.scalar.return_value = command
    session.get.return_value = object()
    delete = AsyncMock()
    monkeypatch.setattr(cleanup, "get_worker_session", lambda: session)
    monkeypatch.setattr(cleanup, "_delete_artifacts", delete)

    assert await cleanup._process_cleanup()
    assert command.status == "cancelled"
    delete.assert_not_awaited()
