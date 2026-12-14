from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.services.rag_index_publication import PUBLICATION_FIELD, publish_index, visible_index_hits


def hit(document_id, publication_id=None):
    payload = {"source_id": str(document_id)}
    if publication_id is not None:
        payload[PUBLICATION_FIELD] = str(publication_id)
    return {"id": str(uuid4()), "payload": payload}


@pytest.mark.asyncio
async def test_search_switches_generation_and_stops_using_legacy_for_that_document():
    session = AsyncMock()
    doc, unaffected, new_revision, incomplete_revision = (uuid4() for _ in range(4))
    old, new, incomplete = hit(doc), hit(doc, new_revision), hit(doc, incomplete_revision)
    another_doc = hit(unaffected)
    candidates = [old, new, incomplete, another_doc]

    session.execute.return_value = []
    assert await visible_index_hits(session, [("current", "current", candidate) for candidate in candidates]) == [old, another_doc]

    session.execute.return_value = [(doc, "current", new_revision)]
    assert await visible_index_hits(session, [("current", "current", candidate) for candidate in candidates]) == [new, another_doc]
    assert await visible_index_hits(
        session, [("legacy", "current", old), ("current", "current", new), ("legacy", "current", another_doc)],
    ) == [new, another_doc]


@pytest.mark.asyncio
async def test_publication_upserts_one_document_binding_without_committing():
    session = AsyncMock()
    doc, revision = uuid4(), uuid4()
    previous = uuid4()
    session.add = Mock()
    session.scalar.return_value = previous
    await publish_index(session, doc, "current", revision, chunks_key="current-chunks")

    sql = session.execute.await_args_list[0].args[0].compile(dialect=postgresql.dialect())
    assert "ON CONFLICT (document_id, collection_name) DO UPDATE" in str(sql)
    assert sql.params == {"document_id": doc, "collection_name": "current", "publication_id": revision, "chunks_key": "current-chunks"}
    retirement = session.add.call_args.args[0]
    assert retirement.publication_id == previous
    assert retirement.document_id == doc
    assert "DELETE FROM rag_index_retirements" in str(session.execute.await_args_list[1].args[0])
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_qdrant_skips_unpublished_candidates_and_keeps_metadata_filter(monkeypatch):
    from qdrant_client import AsyncQdrantClient
    from app.adapters.impl import qdrant

    client = AsyncQdrantClient(":memory:")
    monkeypatch.setattr(qdrant, "AsyncQdrantClient", lambda *args, **kwargs: client)
    try:
        store = qdrant.QdrantVectorStore()
        await store.ensure_collection("docs", 2)
        await store.upsert(
            "docs", [[1.0, 0.0], [0.8, 0.2], [0.9, 0.1]],
            [{"pf_team": "a"}, {"pf_team": "a"}, {"pf_team": "b"}],
            [1, 2, 3],
        )
        hits = await store.search("docs", [1.0, 0.0], filter={"pf_team": "a"}, excluded_point_ids=[1])
        assert [item["id"] for item in hits] == [2]
    finally:
        await client.close()
