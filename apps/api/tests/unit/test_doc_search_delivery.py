from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.agents.context import ToolContext
from app.agents.builtins.collection_doc_search import CollectionDocSearchTool
from app.agents.runtime.rerank_client import RerankClientError, RerankScoredIndex


@pytest.mark.asyncio
@pytest.mark.parametrize(("k", "provider_failure", "rerank_failure"), [
    (1, False, False), (5, False, False), (1, True, False), (1, False, True),
])
async def test_doc_search_delivery(monkeypatch, k, provider_failure, rerank_failure):
    import app.agents.builtins.collection_doc_search as module

    async def run_mock_embedding(function, *args):
        return function(*args)

    monkeypatch.setattr(module, "asyncio", SimpleNamespace(to_thread=run_mock_embedding))
    tenant, source, reference = uuid4(), uuid4(), uuid4()
    other_tenant, stale_source, current_row, stale_row = uuid4(), uuid4(), uuid4(), uuid4()
    session = AsyncMock()
    session.__aenter__.return_value = session
    result = Mock()
    result.all.return_value = [SimpleNamespace(
        source_id=source, id=uuid4(), tenant_id=other_tenant, collection_row_id=current_row,
    )]
    session.scalars.return_value = result
    session.execute.return_value = []
    monkeypatch.setattr('app.core.db.get_session_factory', lambda: lambda: session)
    collection = SimpleNamespace(id=uuid4(), tenant_id=tenant, slug='reglament', collection_type='document',
                                 qdrant_collection_name='reglament', fields=[])
    monkeypatch.setattr('app.services.collection_service.CollectionService', lambda _: SimpleNamespace(get_by_slug=AsyncMock(return_value=collection)))
    embedding_service = SimpleNamespace(
        get_model_info=lambda: SimpleNamespace(dimensions=3, max_tokens=8192, provider='test'),
        embed_texts=lambda texts: [[0.1, 0.2, 0.3] for _ in texts],
    )
    target = SimpleNamespace(model_alias='emb', fingerprint='test-fingerprint', embedding_service=embedding_service,
                             collection_name='reglament_emb')

    failing_embedding = SimpleNamespace(get_model_info=embedding_service.get_model_info,
                                        embed_texts=Mock(side_effect=ConnectionError("test outage")))
    failing_target = SimpleNamespace(model_alias='offline', fingerprint='offline', embedding_service=failing_embedding,
                                     collection_name='reglament_offline')

    class _VectorIndexes:
        def __init__(self, _session):
            pass

        async def resolve(self, _base, alias):
            return failing_target if alias == 'offline' else target

        async def search_targets(self, base, _target, _store):
            return [(f'{base}_{_target.model_alias}', None)]

        @staticmethod
        def merge_filters(*filters):
            clauses = [clause for item in filters if item for clause in item.get('must', [])]
            return {'must': clauses} if clauses else None

    monkeypatch.setattr('app.services.vector_index_service.VectorIndexService', _VectorIndexes)
    monkeypatch.setattr('app.services.collection.vector_lifecycle.CollectionVectorLifecycleService', lambda _: SimpleNamespace(resolve_target_vector_models=AsyncMock(return_value=['offline', 'emb'] if provider_failure else ['emb'])))
    locations = [{'kind': 'page', 'number': 3, 'start': 20, 'end': 100}]
    points = [
        {'id': 'stale', 'score': 0.99, 'payload': {'source_id': str(stale_source), 'text': 'Removed document'}},
        {'id': 'unpublished', 'score': 0.98, 'payload': {'source_id': str(source), 'rag_publication_id': str(uuid4()),
                                                        'text': 'Incomplete revision'}},
        {'id': 'malformed', 'score': 0.95, 'payload': {'source_id': 'invalid', 'text': 'Invalid document'}},
        {'id': 'hit', 'score': 0.9, 'payload': {
            'source_id': str(source), 'chunk_id': 'chunk', 'text': 'Backup before changes', 'locations': locations, 'row_id': str(stale_row),
        }},
    ]

    async def search(**kwargs):
        return [point for point in points if point["id"] not in kwargs["excluded_point_ids"]]

    store = SimpleNamespace(collection_exists=AsyncMock(return_value=True), search=AsyncMock(side_effect=search))
    monkeypatch.setattr('app.adapters.impl.qdrant.QdrantVectorStore', lambda: store)
    monkeypatch.setattr('app.services.embedding_model_config_service.EmbeddingModelConfigService.ensure_registered', AsyncMock())
    rerank = AsyncMock(return_value=[RerankScoredIndex(index=0, score=0.8)])
    if rerank_failure:
        rerank.side_effect = RerankClientError("test outage")
    monkeypatch.setattr('app.agents.runtime.rerank_client.rerank_scores', rerank)
    register = AsyncMock(return_value=SimpleNamespace(id=reference))
    monkeypatch.setattr(module, 'ChatArtifactReferenceService', lambda _: SimpleNamespace(
        register=register, manifest=lambda reference: {'artifact_id': str(reference.id)}))
    tool = CollectionDocSearchTool()
    monkeypatch.setattr(tool, '_get_source_names', AsyncMock(return_value={str(source): 'Regulation'}))
    row_metadata = AsyncMock(return_value={})
    monkeypatch.setattr(tool, '_get_row_metadata', row_metadata)
    out = await tool.v1_0_0(ToolContext(user_id=uuid4(), tenant_id=tenant, chat_id=uuid4()),
                            {'collection_slug': 'reglament', 'query': 'backup', 'k': k})
    if rerank_failure:
        assert not out.success
        assert "requires rerank" in out.error
        register.assert_not_awaited()
        return
    assert out.success, out.error
    if provider_failure:
        failing_embedding.embed_texts.assert_called_once()
        assert out.data["partial"] is True
    assert out.delivery == 'direct'
    assert out.data['hits'][0]['artifact_id'] == str(reference)
    register.assert_awaited_once()
    session.commit.assert_awaited_once()
    assert out.data["total"] == 1
    assert store.search.await_count == (2 if k == 1 else 1)
    if k == 1:
        assert set(store.search.await_args.kwargs["excluded_point_ids"]) == {"unpublished", "malformed"}
    assert out.data["hits"][0]["text"] == "Backup before changes"
    assert out.data["hits"][0]["locations"] == locations
    assert rerank.await_args.kwargs["documents"] == ["Backup before changes"]
    row_metadata.assert_awaited_once_with(session, collection, [str(current_row)])

    statement = session.scalars.await_args.args[0]
    sql = str(statement)
    assert "JOIN ragdocuments ON ragdocuments.id = document_collection_memberships.source_id" in sql
    assert "document_collection_memberships.collection_id =" in sql
    assert "ragdocuments.status !=" in sql
    assert "archived" in statement.compile().params.values()
    assert "tenant_id" not in sql.split("WHERE", 1)[1]
