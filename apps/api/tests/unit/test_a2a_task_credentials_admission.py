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


@pytest.mark.asyncio
@pytest.mark.parametrize(("agent", "status", "code"), [
    (None, 422, "a2a_agent_slug_required"),
    ("  ", 422, "a2a_agent_slug_required"),
    ("absent", 404, "a2a_agent_not_found"),
    ("disabled", 422, "a2a_agent_mode_disabled"),
])
async def test_explicit_agent_never_selects_planner(monkeypatch, agent, status, code):
    lookup = AsyncMock(return_value=SimpleNamespace(slug=agent))
    if agent == "absent":
        lookup.side_effect = a2a.AgentNotFoundError(agent)
    monkeypatch.setattr(a2a, "AgentService", lambda session: SimpleNamespace(get_agent_by_slug=lookup))
    monkeypatch.setattr(a2a, "agent_launch_modes", lambda row: [])
    body = a2a.TaskRequest(task_id="task-1", conversation_id="chat-1", agent=agent, data={})
    with pytest.raises(HTTPException) as error:
        await a2a._route_agent(MagicMock(), body)
    assert error.value.status_code == status
    assert error.value.detail == {"code": code}


@pytest.mark.asyncio
async def test_omitted_agent_selects_planner_and_enabled_agent_is_direct(monkeypatch):
    lookup = AsyncMock(return_value=SimpleNamespace(slug="enabled"))
    monkeypatch.setattr(a2a, "AgentService", lambda session: SimpleNamespace(get_agent_by_slug=lookup))
    monkeypatch.setattr(a2a, "agent_launch_modes", lambda row: [a2a.AgentLaunchMode.A2A])
    data = {"task_id": "task-1", "conversation_id": "chat-1", "data": {}}
    assert await a2a._route_agent(MagicMock(), a2a.TaskRequest(**data)) == (None, "missing_slug")
    lookup.assert_not_awaited()
    assert await a2a._route_agent(MagicMock(), a2a.TaskRequest(**data, agent="enabled")) == (
        "enabled", "a2a_agent",
    )
