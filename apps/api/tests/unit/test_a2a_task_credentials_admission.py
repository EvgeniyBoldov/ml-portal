"""Admission-time validation of A2A run-scoped credentials.

Direct MCP providers deliver a run credential as an arbitrary named header, so
the payload must name a safe header before the task is accepted. Validating at
the admission boundary keeps the failure visible to the caller instead of
surfacing mid-run inside the executor.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api.v1.routers import a2a

SECRET = "per-chat-secret-value"


def _instance(mode: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        slug="dcplaner",
        is_active=True,
        connector_type="mcp",
        mcp_connection_mode=mode,
    )


def _body(payload: dict) -> a2a.TaskRequest:
    return a2a.TaskRequest(
        task_id="task-1",
        conversation_id="chat-1",
        credentials=[{
            "source_slug": "dcplaner",
            "auth_type": "token",
            "token": "opaque-blob",
        }],
        data={"text": "hello"},
    )


@pytest.fixture
def admission(monkeypatch):
    def _build(instance: SimpleNamespace, payload: dict) -> None:
        repo = MagicMock()
        repo.get_by_slug = AsyncMock(return_value=instance)
        monkeypatch.setattr(a2a, "ToolInstanceRepository", lambda session: repo)

        validator = MagicMock()
        validator.validate_credential_payload = MagicMock()
        monkeypatch.setattr(a2a, "CredentialService", lambda session: validator)
        monkeypatch.setattr(a2a, "decrypt_run_credential", lambda **kwargs: payload)

    return _build


@pytest.mark.asyncio
async def test_direct_provider_requires_named_header(admission):
    admission(_instance("direct"), {"token": SECRET})

    with pytest.raises(HTTPException) as exc_info:
        await a2a._resolve_task_credentials(
            MagicMock(), a2a.TaskPrincipal("ns", None, raw_token="bearer"), _body({}),
        )

    assert exc_info.value.status_code == 422
    assert "header" in exc_info.value.detail
    assert SECRET not in exc_info.value.detail


@pytest.mark.asyncio
async def test_direct_provider_rejects_invalid_header_name(admission):
    admission(_instance("direct"), {"token": SECRET, "header": "X Bad Header"})

    with pytest.raises(HTTPException) as exc_info:
        await a2a._resolve_task_credentials(
            MagicMock(), a2a.TaskPrincipal("ns", None, raw_token="bearer"), _body({}),
        )

    assert exc_info.value.status_code == 422
    assert "header" in exc_info.value.detail
    assert SECRET not in exc_info.value.detail


@pytest.mark.asyncio
async def test_direct_provider_rejects_header_value_with_line_break(admission):
    admission(_instance("direct"), {"token": f"{SECRET}\r\nX-Injected: 1", "header": "X-Action-Token"})

    with pytest.raises(HTTPException) as exc_info:
        await a2a._resolve_task_credentials(
            MagicMock(), a2a.TaskPrincipal("ns", None, raw_token="bearer"), _body({}),
        )

    assert exc_info.value.status_code == 422
    assert SECRET not in exc_info.value.detail


@pytest.mark.asyncio
async def test_direct_provider_accepts_named_header(admission):
    admission(_instance("direct"), {"token": SECRET, "header": "X-Action-Token"})

    items = await a2a._resolve_task_credentials(
        MagicMock(), a2a.TaskPrincipal("ns", None, raw_token="bearer"), _body({}),
    )

    assert len(items) == 1
    assert items[0].source_slug == "dcplaner"
    assert items[0].payload == {"token": SECRET, "header": "X-Action-Token"}


@pytest.mark.asyncio
async def test_adapter_provider_does_not_require_header(admission):
    admission(_instance("adapter"), {"token": SECRET})

    items = await a2a._resolve_task_credentials(
        MagicMock(), a2a.TaskPrincipal("ns", None, raw_token="bearer"), _body({}),
    )

    assert len(items) == 1
    assert items[0].payload == {"token": SECRET}
