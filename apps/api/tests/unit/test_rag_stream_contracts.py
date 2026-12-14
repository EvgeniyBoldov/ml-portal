from __future__ import annotations

from fastapi import HTTPException

from app.api.v1.routers.rag.stream import _is_retry_supported, _rag_problem


class TestRagProblem:
    def test_problem_builds_http_exception(self):
        exc = _rag_problem(409, "Ingest already running", "ingest_already_running", stage="extract")
        assert isinstance(exc, HTTPException)
        assert exc.status_code == 409
        assert exc.detail == {
            "error": "Ingest already running",
            "reason": "ingest_already_running",
            "stage": "extract",
        }


class TestRetrySupport:
    def test_extract_supported(self):
        assert _is_retry_supported("extract") is True

    def test_embed_supported(self):
        assert _is_retry_supported("embed.text-embedding-3-small") is True

    def test_index_supported(self):
        assert _is_retry_supported("index.text-embedding-3-small") is True

    def test_chunk_not_supported(self):
        assert _is_retry_supported("chunk") is False
