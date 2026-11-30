"""HTTP to PostgreSQL workflow checks; run with DURABLE_RUNTIME_PG=1."""
from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.deps import db_session, db_uow, get_bearer_user
from app.api.v1.routers import durable_runtime as durable_api
from app.core.db import _db_url
from app.models.base import Base
from app.models.chat import ChatMessages, Chats
from app.models.chat_turn import ChatTurn
from app.models.durable_runtime import (
    DurableRuntimeCommand,
    DurableRuntimeEvent,
    DurableRuntimePause,
    DurableRuntimeRun,
    DurableRuntimeSegment,
)
from app.models.shadow_invocation import ShadowInvocation
from app.models.runtime_plan import (
    RuntimeNeedBinding, RuntimePause as GraphPause, RuntimePlan, RuntimePlanIteration,
    RuntimePlanTask, RuntimeTaskAttempt, RuntimeTaskDependency, RuntimeTaskNeed,
    RuntimeTaskResolution,
)
from app.runtime.interaction import InteractionQuestion, InteractionRequester, RuntimeInteraction
from app.services.durable_runtime_service import DurableRuntimeService

pytestmark = pytest.mark.skipif(os.getenv("DURABLE_RUNTIME_PG") != "1", reason="requires local PostgreSQL")


@pytest.fixture
def database():
    url = _db_url()
    admin_engine = create_async_engine(url, poolclass=NullPool)
    schema = "durable_runtime_api_" + uuid4().hex
    scoped_engine = create_async_engine(
        url,
        connect_args={"server_settings": {"search_path": schema}},
        poolclass=NullPool,
    )
    tables = [model.__table__ for model in (
        Chats, ChatMessages, ChatTurn, RuntimePlan, RuntimePlanIteration,
        RuntimePlanTask, RuntimeTaskDependency, RuntimeTaskNeed, RuntimeNeedBinding,
        RuntimeTaskResolution, RuntimeTaskAttempt, GraphPause,
        DurableRuntimeCommand, DurableRuntimeEvent, DurableRuntimePause,
        DurableRuntimeRun, DurableRuntimeSegment,
        ShadowInvocation,
    )]

    async def create_schema():
        async with admin_engine.begin() as connection:
            await connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        async with scoped_engine.begin() as connection:
            await connection.exec_driver_sql("""
                CREATE TABLE users (
                    id uuid PRIMARY KEY,
                    login varchar(255) NOT NULL UNIQUE,
                    role varchar(20) NOT NULL DEFAULT 'reader',
                    is_admin boolean NOT NULL DEFAULT false,
                    memory_scope_keys varchar[] NOT NULL DEFAULT '{}',
                    is_active boolean NOT NULL DEFAULT true,
                    auth_provider varchar(16) NOT NULL DEFAULT 'local',
                    lifecycle_status varchar(20) NOT NULL DEFAULT 'active',
                    retention_days integer NOT NULL DEFAULT 14,
                    delete_cascade boolean NOT NULL DEFAULT false,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now()
                )
            """)
            await connection.exec_driver_sql("CREATE TABLE tenants (id uuid PRIMARY KEY)")
            await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))

    asyncio.run(create_schema())
    yield async_sessionmaker(scoped_engine, expire_on_commit=False), scoped_engine

    async def drop_schema():
        await scoped_engine.dispose()
        async with admin_engine.begin() as connection:
            await connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        await admin_engine.dispose()

    asyncio.run(drop_schema())


def test_http_admit_duplicate_answer_false_complete_replay_ack(database, monkeypatch):
    sessions, _engine = database
    owner_id, tenant_id = uuid4(), uuid4()

    async def seed_user():
        async with sessions() as session:
            await session.execute(text("INSERT INTO users (id, login) VALUES (:id, :login)"), {
                "id": owner_id,
                "login": f"durable-api-{owner_id}",
            })
            await session.commit()

    asyncio.run(seed_user())
    app = FastAPI()
    app.include_router(durable_api.router, prefix="/api/v1")
    app.dependency_overrides[get_bearer_user] = lambda: SimpleNamespace(id=owner_id)

    async def transaction_session():
        async with sessions() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[db_uow] = transaction_session
    app.dependency_overrides[db_session] = transaction_session

    async def active_tenants(_session, _user):
        return [tenant_id]

    monkeypatch.setattr(durable_api, "resolve_active_user_tenant_ids", active_tenants)
    monkeypatch.setattr(durable_api, "get_settings", lambda: SimpleNamespace(DURABLE_RUNTIME_ENABLED=True))
    monkeypatch.setattr(durable_api, "get_session_factory", lambda: sessions)
    body = {
        "event_id": "mention-1",
        "text": "Ask me to confirm before continuing",
        "timezone": "Europe/Moscow",
        "address": {
            "integration_id": "test-adapter",
            "workspace_id": "workspace-1",
            "conversation_id": "conversation-1",
            "thread_id": "thread-1",
            "source_message_id": "source-1",
        },
    }

    with TestClient(app) as client:
        accepted = client.post("/api/v1/integrations/durable-runs", json=body)
        assert accepted.status_code == 202, accepted.text
        accepted_data = accepted.json()
        duplicate = client.post("/api/v1/integrations/durable-runs", json=body)
        assert duplicate.status_code == 202, duplicate.text
        assert duplicate.json()["run_id"] == accepted_data["run_id"]
        assert duplicate.json()["chat_id"] == accepted_data["chat_id"]

    run_id = UUID(accepted_data["run_id"])
    async def add_boolean_pause():
        async with sessions() as session:
            service = DurableRuntimeService(session)
            requester = InteractionRequester(stage="turn_preflight", entity_id="turn_preflight")
            interaction = RuntimeInteraction.create(
                InteractionQuestion(question="Continue?", response_type="boolean"), requester,
            )
            pause_id = UUID(interaction.id)
            claim = await service.claim_next(worker_id="api-pg-pause")
            assert claim is not None and claim.run_id == run_id
            await service.complete_segment(
                claim,
                status="waiting_confirmation",
                context={"interaction": interaction.model_dump(mode="json")},
                action={"kind": "interaction"},
                public_payload={"pause_id": str(pause_id), "content": "Continue?"},
                pause_id=pause_id,
            )
            await session.commit()
            return pause_id

    pause_id = asyncio.run(add_boolean_pause())
    with TestClient(app) as client:
        stale = client.post(
            f"/api/v1/integrations/durable-runs/{run_id}/responses",
            json={"event_id": "reply-stale", "pause_id": str(uuid4()), "value": False},
        )
        assert stale.status_code == 409

        async def count_messages():
            async with sessions() as session:
                return await session.scalar(select(func.count()).select_from(ChatMessages))

        assert asyncio.run(count_messages()) == 1
        answer = client.post(
            f"/api/v1/integrations/durable-runs/{run_id}/responses",
            json={"event_id": "reply-1", "pause_id": str(pause_id), "value": False},
        )
        assert answer.status_code == 200, answer.text
        assert answer.json()["status"] == "queued"
        duplicate = client.post(
            f"/api/v1/integrations/durable-runs/{run_id}/responses",
            json={"event_id": "reply-1", "pause_id": str(pause_id), "value": False},
        )
        assert duplicate.status_code == 200, duplicate.text

        async def complete_run():
            async with sessions() as session:
                service = DurableRuntimeService(session)
                claim = await service.claim_next(worker_id="api-pg-test")
                assert claim is not None and claim.run_id == run_id
                await service.complete_segment(
                    claim, status="completed", public_payload={"content": "Completed"},
                )
                await session.commit()

        asyncio.run(complete_run())
        replay = client.get(f"/api/v1/integrations/durable-runs/{run_id}/events")
        assert replay.status_code == 200, replay.text
        items = replay.json()["items"]
        assert [item["kind"] for item in items] == ["accepted", "waiting_confirmation", "completed"]
        terminal_event_id = items[-1]["event_id"]
        stream = client.get(
            f"/api/v1/integrations/durable-runs/{run_id}/event-stream",
            headers={"Last-Event-ID": "1"},
        )
        assert stream.status_code == 200
        assert "id: 2\n" in stream.text and "id: 3\n" in stream.text
        assert "id: 1\n" not in stream.text
        ack = client.post(f"/api/v1/integrations/durable-runs/{run_id}/events/{terminal_event_id}/ack")
        assert ack.status_code == 204

    async def verify_rows():
        async with sessions() as session:
            assert await session.scalar(select(func.count()).select_from(Chats)) == 1
            assert await session.scalar(select(func.count()).select_from(ChatMessages)) == 2
            assert await session.scalar(select(func.count()).select_from(DurableRuntimeCommand)) == 1
            command = await session.scalar(select(DurableRuntimeCommand).where(DurableRuntimeCommand.run_id == run_id))
            assert command is not None and command.payload["response"] is False
            event = await session.get(DurableRuntimeEvent, UUID(terminal_event_id))
            assert event is not None and event.status == "delivered"

    asyncio.run(verify_rows())


def test_a2a_admission_and_result_retry(database, monkeypatch):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    import httpx
    from fastapi import Header

    from app.api.v1.routers import a2a, external_assignments
    from app.api.v1.routers.external_assignments import authenticate_connector
    from app.core.config import Settings
    from app.schemas.external_assignment import Connector
    from app.workers import a2a_delivery
    from app.workers import tasks_shadow_invocations

    sessions, _engine = database
    owner_id, other_owner_id, tenant_id = uuid4(), uuid4(), uuid4()
    external_id = uuid4()
    settings = Settings(
        DURABLE_RUNTIME_ENABLED=True,
        A2A_RESULT_ROUTES={
            "clouds:express": {"url": "https://clouds.example/api/v1/a2a/results", "token": "result-token"},
        },
    )
    monkeypatch.setattr(a2a, "get_settings", lambda: settings)
    monkeypatch.setattr(a2a_delivery, "get_settings", lambda: settings)
    monkeypatch.setattr(external_assignments, "get_settings", lambda: settings)

    async def resolve_user(_session, _principal, identity, **_kwargs):
        return SimpleNamespace(id=owner_id if identity.clouds == external_id else other_owner_id)

    async def active_tenants(_repo, _user_id):
        return [str(tenant_id)]

    monkeypatch.setattr(a2a, "_user", resolve_user)
    monkeypatch.setattr(a2a.ApiTokensRepository, "active_tenant_ids", active_tenants)

    @asynccontextmanager
    async def worker_session():
        async with sessions() as session:
            yield session

    async def seed():
        async with sessions() as session:
            await session.execute(text("INSERT INTO tenants (id) VALUES (:id)"), {"id": tenant_id})
            for user_id in (owner_id, other_owner_id):
                await session.execute(text("INSERT INTO users (id, login) VALUES (:id, :login)"), {
                    "id": user_id, "login": str(user_id),
                })
            await session.commit()

    asyncio.run(seed())
    monkeypatch.setattr(a2a_delivery, "get_worker_session", worker_session)
    api = FastAPI()
    api.include_router(a2a.router, prefix="/api/v1")
    api.dependency_overrides[db_uow] = worker_session.__wrapped__
    def connector(x_test_source: str = Header("express")):
        return Connector(type="clouds", id=x_test_source)

    api.dependency_overrides[authenticate_connector] = connector
    body = {
        "task_id": "task-184",
        "conversation_id": "conv-17",
        "source": {"type": "clouds", "id": "express"},
        "reply_to": {"type": "clouds", "id": "express", "data": {"chat_id": "chat-17"}},
        "user": {"clouds": str(external_id)},
        "data": {"text": "Проверь статус заявки 184"},
    }

    def submit(payload):
        with TestClient(api) as client:
            return client.post("/api/v1/a2a/tasks", json=payload)

    def poll(task_id, source="express"):
        with TestClient(api) as client:
            return client.get(f"/api/v1/a2a/tasks/{task_id}", headers={"X-Test-Source": source})

    with ThreadPoolExecutor(max_workers=2) as executor:
        for response in executor.map(submit, [body, body]):
            assert response.status_code == 202, response.text
            assert response.json() == {"task_id": "task-184"}
    assert submit({**body, "user": {"clouds": str(uuid4())}}).status_code == 409
    assert submit({**body, "source": {"type": "clouds", "id": "other"}}).status_code == 403
    assert poll("task-184").json()["status"] == "queued"
    assert poll("task-184", source="other").status_code == 404

    async def verify_delivery():
        async with sessions() as session:
            run = (await session.scalars(select(DurableRuntimeRun))).one()
            segment = (await session.scalars(select(DurableRuntimeSegment))).one()
            service = DurableRuntimeService(session)
            claim = await service.claim_segment(segment.id, worker_id="test")
            await service.complete_segment(claim, status="completed", public_payload={"content": "Согласована."})
            await session.commit()
            assert run.status == "completed"
            assert not await service.pending_assignment_deliveries("clouds", "express", 10)
            assert not await service.claim_outgoing("legacy")
            event, = await service.claim_outgoing("a2a", a2a=True)
            await session.commit()

        calls = []

        def callback(request):
            assert str(request.url) == "https://clouds.example/api/v1/a2a/results"
            assert request.headers["Authorization"] == "Bearer result-token"
            calls.append(json.loads(request.content))
            return httpx.Response(503 if len(calls) == 1 else 204)

        async with httpx.AsyncClient(transport=httpx.MockTransport(callback)) as client:
            await a2a_delivery.deliver_result(client, event)
            async with sessions() as session:
                stored = await session.get(DurableRuntimeEvent, event.id)
                assert stored.status == "pending"
                assert stored.attempts == 1
                assert not await DurableRuntimeService(session).claim_outgoing("a2a", a2a=True)
                stored.available_at = stored.created_at
                await session.flush()
                claimed, = await DurableRuntimeService(session).claim_outgoing("a2a", a2a=True)
                await session.commit()
            await a2a_delivery.deliver_result(client, claimed)
        assert calls == [{
            "event_id": str(event.id), "task_id": "task-184", "conversation_id": "conv-17",
            "status": "succeeded", "result": {"text": "Согласована."},
        }] * 2
        async with sessions() as session:
            stored = await session.get(DurableRuntimeEvent, event.id)
            assert stored.status == "delivered"
            assert stored.attempts == 2

    asyncio.run(verify_delivery())

    assert poll("task-184").json()["result"] == {"text": "Согласована."}
    polling_body = {key: value for key, value in body.items() if key != "reply_to"}
    assert submit({**polling_body, "task_id": "worker-failure"}).status_code == 202

    async def verify_worker_failure():
        async with sessions() as session:
            service = DurableRuntimeService(session)
            segment_id, = await service.list_ready_segment_ids()
            segment = await session.get(DurableRuntimeSegment, segment_id)
            segment.attempt = 8
            await session.flush()
            assert await service.claim_segment(segment_id, worker_id="recovery") is None
            assert not await service.claim_outgoing("a2a", a2a=True)
            await session.commit()

    asyncio.run(verify_worker_failure())
    failed = poll("worker-failure").json()
    assert failed["status"] == "failed"
    assert failed["error"]["code"] == "execution_failed"

    validator = AsyncMock()
    monkeypatch.setattr(a2a, "get_llm_client", lambda: None)
    monkeypatch.setattr(a2a, "ShadowAgentService", lambda *_: SimpleNamespace(
        validate=validator, resolve_scope_context=AsyncMock(),
    ))
    monkeypatch.setattr(tasks_shadow_invocations.execute_shadow_invocation, "delay", lambda *_: None)
    agent_body = {
        **polling_body, "task_id": "direct/1", "target": {"type": "agent", "slug": "data-agent"},
        "data": {"keys": [1, True], "nested": {"optional": None}},
    }
    assert submit(agent_body).status_code == 202
    assert submit(agent_body).status_code == 202
    assert submit({**agent_body, "data": {"keys": []}}).status_code == 409
    assert submit({**polling_body, "task_id": "direct/1"}).status_code == 409
    assert submit({**agent_body, "task_id": "task-184"}).status_code == 409
    assert poll("direct/1").json()["status"] == "queued"
    assert poll("direct/1", source="other").status_code == 404
    validator.assert_awaited_once()
    assert validator.await_args.kwargs == {"user_id": owner_id, "tenant_id": tenant_id, "a2a": True}

    async def finish_agent():
        async with sessions() as session:
            invocation = (await session.scalars(select(ShadowInvocation))).one()
            invocation.status = "completed"
            invocation.result = {"rows": [1, 2], "ok": True}
            await session.commit()

    asyncio.run(finish_agent())
    result = poll("direct/1").json()
    assert result["status"] == "succeeded"
    assert result["result"] == {"rows": [1, 2], "ok": True}
    assert result == poll("direct/1").json()
