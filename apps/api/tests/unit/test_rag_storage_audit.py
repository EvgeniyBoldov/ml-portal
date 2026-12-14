from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.services.rag_storage_audit import _index_report, _object_report


@pytest.mark.asyncio
async def test_audit_counts_only_the_selected_document_and_publication():
    document_id, publication_id = uuid4(), uuid4()
    store = SimpleNamespace(collection_exists=AsyncMock(return_value=True),
                            count_by_filter=AsyncMock(side_effect=[4, 9]))
    report = await _index_report(store, "physical_index", document_id, publication_id, 5)
    assert report["status"] == "point_count_mismatch"
    assert report["active_points"] == 4
    assert report["total_document_points"] == 9
    assert [call.args[1] for call in store.count_by_filter.await_args_list] == [
        {"source_id": str(document_id), "rag_publication_id": str(publication_id)},
        {"source_id": str(document_id)},
    ]


@pytest.mark.asyncio
async def test_audit_reports_unavailable_storage_separately_from_missing_objects():
    store = SimpleNamespace(probe_object=AsyncMock(side_effect=[True, False, PermissionError()]))
    results = await _object_report(store, "rag", ["ready", "lost", "denied"])
    assert [item["status"] for item in results] == ["present", "missing", "unavailable"]
