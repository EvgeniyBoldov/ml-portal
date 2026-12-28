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
from app.models.assignment_integration import AssignmentIntegration, AssignmentIntegrationToken
from app.models.external_assignment_identity import ExternalAssignmentIdentity
from app.models.rbac import RbacRule
from app.models.tenant import UserTenants
from app.models.api_token import ApiToken
from app.models.run_credential import RunCredential
from app.models.tool_instance import ToolInstance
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
        ShadowInvocation, AssignmentIntegration, AssignmentIntegrationToken,
        ExternalAssignmentIdentity, UserTenants, ApiToken, RbacRule,
        ToolInstance, RunCredential,
    )]

    async def create_schema():
        async with admin_engine.begin() as connection:
            await connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        async with scoped_engine.begin() as connection:
            await connection.exec_driver_sql("CREATE TYPE chat_role_enum AS ENUM ('system', 'user', 'assistant', 'tool')")
            await connection.exec_driver_sql("""
                CREATE TABLE users (
                    id uuid PRIMARY KEY,
                    login varchar(255) NOT NULL UNIQUE,
                    password_hash text,
                    email varchar(255),
                    role varchar(20) NOT NULL DEFAULT 'reader',
                    is_admin boolean NOT NULL DEFAULT false,
                    memory_scope_keys varchar[] NOT NULL DEFAULT '{}',
                    is_active boolean NOT NULL DEFAULT true,
                    require_password_change boolean DEFAULT false,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now(),
                    auth_provider varchar(16) NOT NULL DEFAULT 'local',
                    external_id varchar(512),
                    ldap_groups varchar[],
                    last_login_at timestamptz,
                    full_name varchar(255),
                    deactivated_at timestamptz,
                    deactivated_reason varchar(64),
                    lifecycle_status varchar(20) NOT NULL DEFAULT 'active',
                    deprecated_at timestamptz,
                    deprecated_by uuid,
                    deprecated_reason text,
                    retention_days integer NOT NULL DEFAULT 14,
                    delete_cascade boolean NOT NULL DEFAULT false,
                    deprecated_root_kind varchar(32),
                    deprecated_root_id uuid
                )
            """)
            await connection.exec_driver_sql("CREATE TABLE tenants (id uuid PRIMARY KEY, is_active boolean DEFAULT true, lifecycle_status varchar DEFAULT 'active', created_at timestamptz DEFAULT now())")
            await connection.exec_driver_sql("""
                CREATE TABLE agents (
                    id uuid PRIMARY KEY,
                    slug varchar(255) NOT NULL UNIQUE,
                    name varchar(255) NOT NULL,
                    description text,
                    agent_type varchar(20) NOT NULL DEFAULT 'regular',
                    execution_modes text[],
                    tags varchar[],
                    current_version_id uuid,
                    allowed_collection_ids uuid[],
                    allow_all_collections boolean NOT NULL DEFAULT false,
                    provides_keys varchar[],
                    logging_level varchar(10) NOT NULL DEFAULT 'brief',
                    model varchar(100),
                    temperature double precision,
                    requires_confirmation_for_write boolean,
                    risk_level varchar(20),
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now(),
                    lifecycle_status varchar(20) NOT NULL DEFAULT 'active',
                    deprecated_at timestamptz,
                    deprecated_by uuid,
                    deprecated_reason text,
                    retention_days integer NOT NULL DEFAULT 14,
                    delete_cascade boolean NOT NULL DEFAULT false,
                    deprecated_root_kind varchar(32),
                    deprecated_root_id uuid
                )
            """)
            await connection.exec_driver_sql("""
                CREATE TABLE collections (
                    id uuid PRIMARY KEY,
                    slug varchar(255) NOT NULL UNIQUE,
                    name varchar(255) NOT NULL,
                    is_active boolean NOT NULL DEFAULT true,
                    lifecycle_status varchar(20) NOT NULL DEFAULT 'active'
                )
            """)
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
    from app.core.config import Settings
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

    async def active_tenants(_repo, _user_id):
        return [str(tenant_id)]

    monkeypatch.setattr(a2a.AssignmentIntegrationsService, "ensure_runtime_owner",
                        AsyncMock(return_value=(owner_id, tenant_id)))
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
                await session.execute(text(
                    "UPDATE users SET auth_provider = 'ldap', last_login_at = now() WHERE id = :id"
                ), {"id": user_id})
                session.add(ExternalAssignmentIdentity(
                    source="clouds:express",
                    external_id=str(external_id if user_id == owner_id else other_owner_id),
                    user_id=user_id,
                ))
            await session.execute(text(
                "INSERT INTO agents (id, slug, name, execution_modes) "
                "VALUES (:id, 'data-agent', 'Data Agent', ARRAY['a2a'])"
            ), {"id": uuid4()})
            await session.commit()

    asyncio.run(seed())
    monkeypatch.setattr(a2a_delivery, "get_worker_session", worker_session)
    api = FastAPI()
    api.include_router(a2a.router, prefix="/api/v1")
    api.dependency_overrides[db_uow] = worker_session.__wrapped__
    def connector(x_test_source: str = Header("express")):
        if x_test_source == "express":
            return a2a.TaskPrincipal("integration:express", owner_id, SimpleNamespace(source="clouds:express"))
        return a2a.TaskPrincipal("integration:other", other_owner_id)

    api.dependency_overrides[a2a.authenticate_task] = connector
    body = {
        "task_id": "task-184",
        "conversation_id": "conv-17",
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

    legacy_source = {"type": "clouds", "id": "other"}
    with ThreadPoolExecutor(max_workers=2) as executor:
        for response in executor.map(submit, [body, {**body, "source": legacy_source}]):
            assert response.status_code == 202, response.text
            assert response.json() == {"task_id": "task-184"}
    assert submit({**body, "user": {"clouds": str(other_owner_id)}}).status_code == 409
    assert submit({**body, "source": {"type": "clouds"}}).status_code == 422
    assert poll("task-184").json()["status"] == "queued"
    assert poll("task-184", source="other").status_code == 404
    assert submit({**body, "allow_confirmation": False}).status_code == 202
    assert submit({**body, "allow_confirmation": True}).status_code == 409
    assert submit({**body, "allow_input": False}).status_code == 202
    assert submit({**body, "allow_input": True}).status_code == 409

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
        **polling_body, "task_id": "direct/1", "agent": "data-agent",
        "data": {"keys": [1, True], "nested": {"optional": None}},
    }
    assert submit(agent_body).status_code == 202
    assert submit(agent_body).status_code == 202
    assert submit({**agent_body, "data": {"keys": []}}).status_code == 409
    assert submit({**agent_body, "agent": None}).status_code == 422
    assert submit({key: value for key, value in agent_body.items() if key != "agent"}).status_code == 409
    assert submit({**agent_body, "task_id": "task-184"}).status_code == 409
    assert poll("direct/1").json()["status"] == "queued"
    assert poll("direct/1", source="other").status_code == 404
    validator.assert_awaited_once()
    assert validator.await_args.kwargs == {"user_id": owner_id, "tenant_id": tenant_id, "a2a": True}

    async def finish_agent(output):
        async with sessions() as session:
            queued = select(ShadowInvocation).where(ShadowInvocation.status == "queued")
            invocation = (await session.scalars(queued)).one()
            invocation.status = "completed"
            invocation.result = output
            await session.commit()

    asyncio.run(finish_agent({"rows": [1, 2], "ok": True}))
    result = poll("direct/1").json()
    assert result["status"] == "succeeded"
    assert result["result"] == {"rows": [1, 2], "ok": True}
    assert result == poll("direct/1").json()

    text_body = {**agent_body, "task_id": "direct/text", "source": legacy_source}
    assert submit(text_body).status_code == 202
    asyncio.run(finish_agent("Готово."))
    result = poll("direct/text").json()
    assert result["status"] == "succeeded"
    assert result["result"] == "Готово."


def test_a2a_uses_token_principal_and_integration_rbac(database, monkeypatch):
    from unittest.mock import AsyncMock

    from app.api.deps import require_admin
    from app.api.v1.routers import a2a
    from app.api.v1.routers.admin import lifecycle, rbac
    from app.core.config import Settings
    from app.core.exceptions import install_exception_handlers
    from app.core.security import UserCtx
    from app.runtime.memory.read_policy import allowed_source_collections
    from app.runtime.pipeline import RuntimePipeline
    from app.services import bearer_authentication_service
    from app.services.assignment_integrations import AssignmentIntegrationsService
    from app.services.personal_access_token_service import PersonalAccessTokenService
    from app.services.platform_settings_service import PlatformSettingsProvider
    from app.repositories.tenants_repo import AsyncTenantsRepository
    from app.workers import tasks_shadow_invocations

    sessions, _engine = database
    person_id, tenant_id, agent_id = uuid4(), uuid4(), uuid4()
    collection_id, other_collection_id = uuid4(), uuid4()
    settings = Settings(DURABLE_RUNTIME_ENABLED=True, PAT_ENABLED=True)
    monkeypatch.setattr(a2a, "get_settings", lambda: settings)
    monkeypatch.setattr(bearer_authentication_service, "get_settings", lambda: settings)
    monkeypatch.setattr(bearer_authentication_service, "get_session_factory", lambda: sessions)
    monkeypatch.setattr("app.services.personal_access_token_service.get_settings", lambda: settings)
    monkeypatch.setattr(AsyncTenantsRepository, "get_platform_default", AsyncMock(return_value=SimpleNamespace(
        id=tenant_id, is_active=True, lifecycle_status="active",
    )))

    monkeypatch.setattr(PlatformSettingsProvider, "get_instance", lambda: SimpleNamespace(
        get_config=AsyncMock(return_value={"default_collection_allow": True}),
    ))

    async def seed():
        async with sessions.begin() as session:
            await session.execute(text("INSERT INTO tenants (id) VALUES (:id)"), {"id": tenant_id})
            await session.execute(text(
                "INSERT INTO users (id, login, email) VALUES (:id, 'initiator', 'person@example.org')"
            ), {"id": person_id})
            session.add(UserTenants(user_id=person_id, tenant_id=tenant_id, is_default=True))
            await session.execute(text(
                "INSERT INTO agents (id, slug, name, execution_modes) "
                "VALUES (:id, 'data-agent', 'Data Agent', ARRAY['a2a'])"
            ), {"id": agent_id})
            await session.execute(text(
                "INSERT INTO collections (id, slug, name) VALUES "
                "(:allowed, 'integration-docs', 'Integration docs'), (:other, 'shared-docs', 'Shared docs')"
            ), {"allowed": collection_id, "other": other_collection_id})
            _, personal = await PersonalAccessTokenService(session).create(
                user_id=person_id, name="Personal", expires_days=1,
            )
            service = AssignmentIntegrationsService(session)
            integration, _, first = await service.issue_for_name("Clouds", "First", "Operator", 1)
            rotated, _, second = await service.issue_for_name("Clouds", "Rotated", "Operator", 1)
            assert rotated.id == integration.id
            session.add(RbacRule(level="user", owner_user_id=person_id, owner_platform=False,
                                 resource_type="agent", resource_id=agent_id, effect="allow"))
            session.add_all([
                RbacRule(level="platform", owner_platform=True, resource_type="agent",
                         resource_id=agent_id, effect="allow"),
                RbacRule(level="tenant", owner_tenant_id=tenant_id, owner_platform=False,
                         resource_type="instance", resource_id=other_collection_id, effect="allow"),
            ])
            return integration.id, personal, first, second

    integration_id, personal, first, second = asyncio.run(seed())

    api = FastAPI()
    install_exception_handlers(api)
    api.include_router(a2a.router, prefix="/api/v1")
    api.include_router(rbac.router, prefix="/api/v1/admin/rbac")
    api.include_router(lifecycle.router, prefix="/api/v1/admin/lifecycle")
    api.dependency_overrides[require_admin] = lambda: UserCtx(id=str(person_id), is_admin=True)
    monkeypatch.setattr(a2a, "get_llm_client", lambda: None)
    monkeypatch.setattr(a2a.AgentService, "resolve_published_version", AsyncMock(
        return_value=SimpleNamespace(status="published"),
    ))
    monkeypatch.setattr(a2a.ShadowAgentService, "resolve_scope_context", AsyncMock())
    monkeypatch.setattr(tasks_shadow_invocations.execute_shadow_invocation, "delay", lambda *_: None)

    async def transaction_session():
        async with sessions() as session:
            yield session
            await session.commit()

    api.dependency_overrides[db_uow] = transaction_session
    api.dependency_overrides[db_session] = transaction_session
    body = {"task_id": "direct", "conversation_id": "conv", "agent": "data-agent", "data": {}}

    async def runtime_visibility():
        async with sessions() as session:
            integration = await session.get(AssignmentIntegration, integration_id)
            owner_id = integration.runtime_user_id
            platform = SimpleNamespace(
                config={"default_collection_allow": True},
                available_agents_for_planner=lambda _: [{"slug": "data-agent"}, {"slug": "no-rule"}],
            )
            agents, audit = await RuntimePipeline._resolve_available_agents_for_planner(
                SimpleNamespace(_session=session), platform=platform, explicit_slug=None,
                user_id=owner_id, tenant_id=tenant_id,
            )
            assert audit["default_collection_allow"] is False
            collections = await allowed_source_collections(session, user_id=owner_id, tenant_id=tenant_id)
            return [agent["slug"] for agent in agents], audit["denied_by_rbac"], collections

    def headers(token):
        return {"Authorization": f"Bearer {token}"}

    with TestClient(api) as client:
        path = "/api/v1/a2a/tasks"
        legacy_body = {**body, "source": {"type": "clouds", "id": "express"}}
        legacy_headers = {"X-Assignment-Connector": "clouds:express"}
        assert client.post(path, json=legacy_body, headers=legacy_headers).status_code == 401
        assert client.post(path, json=legacy_body, headers=legacy_headers | headers(personal)).status_code == 202
        assert client.post(path, json=body, headers=headers(personal)).status_code == 202
        assert client.get(f"{path}/direct", headers=headers(first)).status_code == 404
        assert client.post(path, json=legacy_body, headers=legacy_headers | headers(first)).status_code == 403
        rules = "/api/v1/admin/rbac"
        rule = {"level": "integration", "owner_integration_id": str(integration_id), "effect": "allow"}
        agent_rule = {**rule, "resource_type": "agent", "resource_id": str(agent_id)}
        response = client.post(rules, json=agent_rule)
        assert response.status_code == 201, response.text
        agent_rule_id = response.json()["id"]
        response = client.post(rules, json=agent_rule)
        assert response.status_code == 409, response.text

        response = client.post(rules, json={**rule, "resource_type": "instance", "resource_id": str(collection_id)})
        assert response.status_code == 201, response.text
        collection_rule_id = response.json()["id"]
        listed = client.get(f"{rules}/rules", params={"owner_integration_id": str(integration_id)}).json()
        assert {item["id"] for item in listed} == {agent_rule_id, collection_rule_id}
        assert {item["owner"]["name"] for item in listed} == {"Clouds"}

        def explain(resource_type, resource_id):
            response_ = client.post(f"{rules}/explain-access", json={
                "integration_id": str(integration_id), "resource_type": resource_type, "resource_id": str(resource_id),
            })
            assert response_.status_code == 200, response_.text
            return response_.json()

        assert explain("agent", agent_id)["effect"] == "allow"
        assert explain("instance", collection_id)["effect"] == "allow"
        assert explain("instance", other_collection_id)["effect"] == "deny"
        assert client.post(path, json=body, headers=headers(first)).status_code == 202
        assert client.get(f"{path}/direct", headers=headers(second)).json()["status"] == "queued"
        assert asyncio.run(runtime_visibility()) == (["data-agent"], ["no-rule"], [collection_id])

        assert client.patch(f"{rules}/{collection_rule_id}", json={"effect": "deny"}).status_code == 200
        assert explain("instance", collection_id)["effect"] == "deny"
        assert asyncio.run(runtime_visibility())[2] == []
        archive = client.delete(f"/api/v1/admin/lifecycle/rbac_rule/{agent_rule_id}")
        assert archive.status_code == 200, archive.text
        assert archive.json()["lifecycle_status"] == "deprecated"
        assert explain("agent", agent_id)["effect"] == "deny"
        assert client.post(path, json={**body, "task_id": "after-archive"}, headers=headers(first)).status_code == 403
        assert asyncio.run(runtime_visibility()) == ([], ["data-agent", "no-rule"], [])
        assert client.delete(f"{rules}/{agent_rule_id}").status_code == 204
        assert explain("agent", agent_id)["layers"][0]["rule_id"] is None

    async def verify():
        async with sessions() as session:
            integration = await session.get(AssignmentIntegration, integration_id)
            assert integration.runtime_user_id not in {None, person_id}
            rows = (await session.scalars(select(ShadowInvocation))).all()
            assert {row.user_id for row in rows} == {person_id, integration.runtime_user_id}

    asyncio.run(verify())


def test_a2a_agent_slug_routes_between_planner_and_single_agent(database, monkeypatch, caplog):
    """A known A2A-enabled slug launches one agent; anything else runs the planner."""
    import asyncio
    from unittest.mock import AsyncMock

    from app.api.v1.routers import a2a
    from app.core.config import Settings
    from app.core.exceptions import install_exception_handlers
    from app.runtime.interaction import InteractionQuestion, InteractionRequired
    from app.services import durable_runtime_execution as execution
    from app.services.durable_runtime_integration_service import a2a_task_key
    from app.workers import tasks_shadow_invocations

    sessions, _engine = database
    owner_id, tenant_id = uuid4(), uuid4()
    settings = Settings(DURABLE_RUNTIME_ENABLED=True)
    monkeypatch.setattr(a2a, "get_settings", lambda: settings)

    async def active_tenants(_repo, _user_id):
        return [str(tenant_id)]

    monkeypatch.setattr(a2a.ApiTokensRepository, "active_tenant_ids", active_tenants)

    async def seed():
        async with sessions() as session:
            await session.execute(text("INSERT INTO tenants (id) VALUES (:id)"), {"id": tenant_id})
            await session.execute(text("INSERT INTO users (id, login) VALUES (:id, :login)"),
                                  {"id": owner_id, "login": f"a2a-route-{owner_id}"})
            await session.execute(text(
                "INSERT INTO agents (id, slug, name, execution_modes) "
                "VALUES (:id, 'runtime-only', 'Runtime Agent', ARRAY['runtime'])"
            ), {"id": uuid4()})
            await session.execute(text(
                "INSERT INTO agents (id, slug, name, execution_modes) "
                "VALUES (:id, 'data-agent', 'Data Agent', ARRAY['a2a'])"
            ), {"id": uuid4()})
            await session.commit()

    asyncio.run(seed())

    validator = AsyncMock()
    monkeypatch.setattr(a2a, "get_llm_client", lambda: None)
    monkeypatch.setattr(a2a, "ShadowAgentService", lambda *_: SimpleNamespace(
        validate=validator, resolve_scope_context=AsyncMock(),
    ))
    monkeypatch.setattr(tasks_shadow_invocations.execute_shadow_invocation, "delay", lambda *_: None)

    api = FastAPI()
    install_exception_handlers(api)
    api.include_router(a2a.router, prefix="/api/v1")

    async def transaction_session():
        async with sessions() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    api.dependency_overrides[db_uow] = transaction_session

    def connector():
        return a2a.TaskPrincipal(f"user:{owner_id}", owner_id)

    api.dependency_overrides[a2a.authenticate_task] = connector

    def task(task_id, agent):
        body = {
            "task_id": task_id, "conversation_id": "conv-route",
            "data": {"text": "Проверь статус заявки 184"},
        }
        if agent is not None:
            body["agent"] = agent
        return body

    async def execute_direct():
        async with sessions() as session:
            service = DurableRuntimeService(session)
            run = await service.get_run_by_admission_key(a2a_task_key(f"user:{owner_id}", "route-direct-interactive"))
            segment_id = await session.scalar(select(DurableRuntimeSegment.id).where(
                DurableRuntimeSegment.run_id == run.id, DurableRuntimeSegment.status == "queued",
            ))
            claim = await service.claim_segment(segment_id, worker_id="test")
            await session.commit()
            await execution.execute_claimed_segment(claim, session=session, llm_client=None, redis_client=None)

    async def invoke_direct(request, *, direct, **_):
        assert request.agent == "data-agent"
        assert request.data == {"record": {"number": 184}}
        if len(direct.answers) < 2:
            boolean = bool(direct.answers)
            requester = InteractionRequester(stage="agent", entity_id="agent", task_id=str(direct.claim.run_id),
                                             agent_slug=request.agent)
            raise InteractionRequired(RuntimeInteraction.create(
                InteractionQuestion(question="Continue?" if boolean else "Which project?",
                                    response_type="boolean" if boolean else "text"),
                requester, checkpoint={"agent_version_id": str(owner_id)},
                operation={"a2a_target_bound": True, "operation_fingerprint": "bound"} if boolean else None,
            ))
        assert [answer["response"] for answer in direct.answers] == ["NIMS", True]
        assert len(direct.confirmation_tokens) == 1
        return SimpleNamespace(result={"total": 42})

    monkeypatch.setattr(execution, "ShadowAgentService", lambda *_: SimpleNamespace(invoke=invoke_direct))
    monkeypatch.setattr(execution, "get_session_factory", lambda: sessions)

    with TestClient(api) as client:
        headers = {"X-Test-Source": "express"}
        for slug, expected in (("ghost-agent", 404), (" ", 422), ("runtime-only", 422)):
            rejected = client.post("/api/v1/a2a/tasks", json=task("bad-route", slug), headers=headers)
            assert rejected.status_code == expected, rejected.text
        planner = client.post("/api/v1/a2a/tasks", json=task("route-missing", None), headers=headers)
        assert planner.status_code == 202, planner.text
        direct = client.post("/api/v1/a2a/tasks", json=task("route-direct", "data-agent"), headers=headers)
        assert direct.status_code == 202, direct.text
        body = {
            **task("route-direct-interactive", "data-agent"),
            "data": {"record": {"number": 184}},
            "allow_confirmation": True, "allow_input": True,
        }
        for _ in range(2):
            interactive = client.post("/api/v1/a2a/tasks", json=body, headers=headers)
            assert interactive.status_code == 202, interactive.text
        conflict = client.post("/api/v1/a2a/tasks", json={**body, "allow_input": False}, headers=headers)
        assert conflict.status_code == 409, conflict.text

        task_url = "/api/v1/a2a/tasks/route-direct-interactive"
        for field, value in (("input", "NIMS"), ("confirmation", True)):
            asyncio.run(execute_direct())
            polling = client.get(task_url, headers=headers)
            assert polling.status_code == 200, polling.text
            assert polling.json()["status"] == f"waiting_{field}"
            response = {
                "pause_id": polling.json()[field]["pause_id"], "event_id": f"answer-{field}", "value": value,
            }
            for _ in range(2):
                accepted = client.post(f"{task_url}/responses", headers=headers, json=response)
                assert accepted.status_code == 202, accepted.text
        asyncio.run(execute_direct())
        terminal = client.get(task_url, headers=headers)
        assert terminal.json()["status"] == "succeeded"
        assert terminal.json()["result"] == {"total": 42}

        settings.DURABLE_RUNTIME_ENABLED = False
        invalid = {**task("route-invalid", None), "data": {"text": "   "}}
        rejected = client.post("/api/v1/a2a/tasks", json=invalid, headers=headers)
        assert rejected.status_code == 422, rejected.text
        disabled = client.post("/api/v1/a2a/tasks", json=task("route-disabled", None), headers=headers)
        assert disabled.status_code == 503, disabled.text
        assert disabled.json()["code"] == "a2a_runtime_disabled"
        assert "task_id='route-disabled' http_status=503 code='a2a_runtime_disabled'" in caplog.text

    assert all(call.args[0].agent == "data-agent" for call in validator.await_args_list)
    assert validator.await_count == 4

    async def verify_routing():
        async with sessions() as session:
            invocations = (await session.scalars(select(ShadowInvocation))).all()
            assert [row.agent for row in invocations] == ["data-agent"]
            runs = {row.request_payload["event_id"]: row for row in
                    (await session.scalars(select(DurableRuntimeRun))).all()}
            assert set(runs) == {"route-missing", "route-direct-interactive"}
            interactive = runs["route-direct-interactive"]
            assert interactive.request_payload["direct_agent"]["data"] == body["data"]
            assert interactive.recipient["a2a"]["agent"] == "data-agent"

    asyncio.run(verify_routing())


def test_a2a_confirmation_polling_and_responses(database, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timedelta, timezone

    from fastapi import Header

    from app.api.v1.routers import a2a
    from app.core.config import Settings
    from app.core.exceptions import install_exception_handlers
    from app.runtime.interaction import InteractionQuestion
    from app.services.durable_runtime_execution import DurableExecutionSegment, _build_execution_input
    from app.services.durable_runtime_integration_service import a2a_task_key

    sessions, _engine = database
    owner_id, tenant_id = uuid4(), uuid4()
    monkeypatch.setattr(a2a, "get_settings", lambda: Settings(DURABLE_RUNTIME_ENABLED=True))

    async def seed():
        async with sessions.begin() as session:
            await session.execute(text("INSERT INTO tenants (id) VALUES (:id)"), {"id": tenant_id})
            await session.execute(text("INSERT INTO users (id, login) VALUES (:id, 'a2a-confirm')"), {"id": owner_id})
            session.add(UserTenants(user_id=owner_id, tenant_id=tenant_id, is_default=True))

    async def transaction_session():
        async with sessions.begin() as session:
            yield session

    def connector(x_test_source: str = Header("origin")):
        return a2a.TaskPrincipal(f"test:{x_test_source}", owner_id)

    async def pause_task(task_id, *, allow, textual=False, expired=False):
        async with sessions.begin() as session:
            runtime = DurableRuntimeService(session)
            run = await runtime.get_run_by_admission_key(a2a_task_key("test:origin", task_id))
            segment_id = await session.scalar(select(DurableRuntimeSegment.id).where(
                DurableRuntimeSegment.run_id == run.id,
            ))
            claim = await runtime.claim_segment(segment_id, worker_id="test", lease_seconds=60)
            interaction = RuntimeInteraction.create(
                InteractionQuestion(
                    question="В каком проекте?" if textual else "Создать тикет в NIMS?",
                    response_type="text" if textual else "boolean",
                ),
                InteractionRequester(stage="agent", entity_id="agent", task_id="jira"),
                checkpoint={"private_data": "private"},
                operation=None if textual else {"a2a_target_bound": True, "operation_fingerprint": "private"},
            )
            context = {"interaction": interaction.model_dump(), "pause_id": interaction.id}
            segment = DurableExecutionSegment(session, claim)
            segment.delegated = True
            segment.a2a_confirmation_allowed = allow and not textual
            segment.a2a_input_allowed = allow and textual
            failure = segment.a2a_pause_failure(context)
            if failure is not None:
                await segment.finish("failed", public_payload=failure)
            else:
                await segment.finish(interaction.reason, context=context)
            if expired:
                pause = await session.get(DurableRuntimePause, UUID(interaction.id))
                pause.wake_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            return interaction.id

    async def expire():
        async with sessions.begin() as session:
            await DurableRuntimeService(session).expire_due_a2a_interactions()

    async def verify_response(task_id, textual):
        async with sessions.begin() as session:
            runtime = DurableRuntimeService(session)
            run = await runtime.get_run_by_admission_key(a2a_task_key("test:origin", task_id))
            segments = (await session.scalars(select(DurableRuntimeSegment).where(
                DurableRuntimeSegment.run_id == run.id,
            ).order_by(DurableRuntimeSegment.sequence))).all()
            assert [segment.status for segment in segments] == ["completed", "queued"]
            claim = await runtime.claim_segment(segments[-1].id, worker_id="test", lease_seconds=60)
            turn = await session.get(ChatTurn, run.chat_turn_id)
            content, meta, tokens = await _build_execution_input(session, claim, turn, tenant_id, "Create issue")
            if textual:
                assert claim.reason == "a2a_input"
                assert content == "false"
                assert meta["resume_checkpoint"]["interaction_response"] == "false"
                assert meta["resume_checkpoint"]["original_goal"] == "Create issue"
                assert "a2a_confirmation_task_id" not in meta
                assert tokens == []
            else:
                assert meta["a2a_confirmation_task_id"] == "jira"
                assert len(tokens) == 1
            await runtime.complete_segment(claim, status="completed", public_payload={"content": "Done"})

    asyncio.run(seed())
    api = FastAPI()
    install_exception_handlers(api)
    api.include_router(a2a.router, prefix="/api/v1")
    api.dependency_overrides[db_uow] = transaction_session
    api.dependency_overrides[a2a.authenticate_task] = connector
    path = "/api/v1/a2a/tasks"

    with TestClient(api) as client:
        for task_id in ("approval/1", "declined", "expired", "automatic", "input", "input-expired", "input-automatic"):
            textual = task_id.startswith("input")
            allow = not task_id.endswith("automatic")
            field = "input" if textual else "confirmation"
            expired = task_id.endswith("expired")
            accepted = client.post(path, json={
                "task_id": task_id, "conversation_id": "conv", f"allow_{field}": allow,
                "data": {"text": "Create issue"},
            })
            assert accepted.status_code == 202, accepted.text
            pause_id = asyncio.run(pause_task(task_id, allow=allow, textual=textual, expired=expired))
            url = f"{path}/{task_id}"
            state = client.get(url).json()
            if not allow:
                assert state["status"] == "failed"
                assert state["error"]["code"] == ("input_required" if textual else "confirmation_not_allowed")
                assert field not in state
                continue
            assert state["status"] == f"waiting_{field}"
            assert state[field]["pause_id"] == pause_id
            assert state[field]["question"] == ("В каком проекте?" if textual else "Создать тикет в NIMS?")
            assert state[field]["expires_at"].endswith("Z")
            assert state == client.get(url).json()
            assert "private" not in str(state)

            answer = {"event_id": "message-1", "pause_id": pause_id,
                      "value": "  false  " if textual else task_id != "declined"}
            assert client.post(f"{url}/responses", json=answer, headers={"X-Test-Source": "other"}).status_code == 404
            if expired:
                rejected = client.post(f"{url}/responses", json=answer)
                assert rejected.status_code == 409
                assert rejected.json()["code"] == f"{field}_conflict"
                asyncio.run(expire())
                assert client.get(url).json()["error"]["code"] == f"{field}_expired"
                continue
            wrong_type = True if textual else "true"
            assert client.post(f"{url}/responses", json={**answer, "value": wrong_type}).status_code == 422
            stale = client.post(f"{url}/responses", json={**answer, "pause_id": str(uuid4())})
            assert stale.status_code == 409
            assert stale.json()["code"] == f"{field}_conflict"
            if textual:
                for bad_text in ("  ", "x" * 4001):
                    assert client.post(f"{url}/responses", json={**answer, "value": bad_text}).status_code == 422
            if task_id in {"approval/1", "input"}:
                attempts = [answer, {**answer, "event_id": "competing-message"} if textual else answer]
                with ThreadPoolExecutor(max_workers=2) as executor:
                    replies = list(executor.map(lambda attempt: client.post(f"{url}/responses", json=attempt), attempts))
                assert sorted(reply.status_code for reply in replies) == ([202, 409] if textual else [202, 202])
                if textual:
                    answer = next(attempt for attempt, reply in zip(attempts, replies) if reply.status_code == 202)
                assert client.get(url).json()["status"] == "queued"
                asyncio.run(verify_response(task_id, textual))
                assert client.get(url).json()["status"] == "succeeded"
            else:
                assert client.post(f"{url}/responses", json=answer).status_code == 202
                assert client.get(url).json()["error"]["code"] == "confirmation_declined"
            assert client.post(f"{url}/responses", json=answer).status_code == 202
            changed = client.post(f"{url}/responses", json={**answer, "value": "false" if textual else not answer["value"]})
            assert changed.status_code == 409
            assert changed.json()["code"] == f"{field}_conflict"
            assert client.post(f"{url}/responses", json={**answer, "event_id": "late"}).status_code == 409


def test_a2a_task_credentials_are_decrypted_stored_and_loaded(database, monkeypatch):
    """Run credentials travel encrypted with the integration token key, are
    decrypted at admission, stored server-encrypted, and load back as
    execution overrides for the matching source slug."""
    from unittest.mock import AsyncMock

    from app.api.v1.routers import a2a
    from app.core.config import Settings
    from app.core.crypto import get_crypto_service
    from app.core.exceptions import install_exception_handlers
    from app.services import bearer_authentication_service
    from app.services.a2a_run_token_crypto import encrypt_run_credential
    from app.services.assignment_integrations import AssignmentIntegrationsService
    from app.services.run_credential_service import RunCredentialService
    from app.services.platform_settings_service import PlatformSettingsProvider
    from app.repositories.tenants_repo import AsyncTenantsRepository
    from app.workers import tasks_shadow_invocations

    sessions, _engine = database
    person_id, tenant_id, agent_id, instance_id = uuid4(), uuid4(), uuid4(), uuid4()
    settings = Settings(DURABLE_RUNTIME_ENABLED=True)
    monkeypatch.setattr(a2a, "get_settings", lambda: settings)
    monkeypatch.setattr(bearer_authentication_service, "get_settings", lambda: settings)
    monkeypatch.setattr(bearer_authentication_service, "get_session_factory", lambda: sessions)
    monkeypatch.setattr(PlatformSettingsProvider, "get_instance", lambda: SimpleNamespace(
        get_config=AsyncMock(return_value={"default_collection_allow": True}),
    ))
    monkeypatch.setattr(AsyncTenantsRepository, "get_platform_default", AsyncMock(return_value=SimpleNamespace(
        id=tenant_id, is_active=True, lifecycle_status="active",
    )))
    monkeypatch.setattr(a2a, "get_llm_client", lambda: None)
    monkeypatch.setattr(a2a.AgentService, "resolve_published_version", AsyncMock(
        return_value=SimpleNamespace(status="published"),
    ))
    monkeypatch.setattr(a2a.ShadowAgentService, "resolve_scope_context", AsyncMock())
    monkeypatch.setattr(tasks_shadow_invocations.execute_shadow_invocation, "delay", lambda *_: None)

    async def seed():
        async with sessions.begin() as session:
            await session.execute(text("INSERT INTO tenants (id) VALUES (:id)"), {"id": tenant_id})
            await session.execute(text(
                "INSERT INTO users (id, login, email) VALUES (:id, 'cred-user', 'cred@example.org')"
            ), {"id": person_id})
            session.add(UserTenants(user_id=person_id, tenant_id=tenant_id, is_default=True))
            await session.execute(text(
                "INSERT INTO agents (id, slug, name, execution_modes) "
                "VALUES (:id, 'data-agent', 'Data Agent', ARRAY['a2a'])"
            ), {"id": agent_id})
            session.add(ToolInstance(
                id=instance_id, slug="external-system", name="External System",
                instance_kind="data", connector_type="mcp", placement="remote",
                domain="external", url="https://external.example", config={}, is_active=True,
            ))
            integration, _, token = await AssignmentIntegrationsService(session).issue_for_name(
                "External", "Cred bot", "Operator", 1,
            )
            # Integration principals resolve only integration-level rules.
            session.add(RbacRule(level="integration", owner_integration_id=integration.id,
                                 resource_type="agent", resource_id=agent_id, effect="allow"))
            return integration.id, token

    integration_id, token = asyncio.run(seed())

    api = FastAPI()
    install_exception_handlers(api)
    api.include_router(a2a.router, prefix="/api/v1")

    async def transaction_session():
        async with sessions() as session:
            yield session
            await session.commit()

    api.dependency_overrides[db_uow] = transaction_session
    api.dependency_overrides[db_session] = transaction_session

    def body(task_id, credentials=None):
        payload = {"task_id": task_id, "conversation_id": "conv", "agent": "data-agent", "data": {}}
        if credentials is not None:
            payload["credentials"] = credentials
        return payload

    def credential_entry(task_id, payload, key=token):
        blob = encrypt_run_credential(bearer_token=key, task_id=task_id, payload=payload)
        return {"source_slug": "external-system", "auth_type": "bearer", "token": blob}

    task_id = "cred-task"
    headers = {"Authorization": f"Bearer {token}"}

    with TestClient(api) as client:
        path = "/api/v1/a2a/tasks"
        good = credential_entry(task_id, {"token": "transient-token"})
        response = client.post(path, json=body(task_id, [good]), headers=headers)
        assert response.status_code == 202, response.text

        # Replay with a refreshed blob for the same task stays idempotent.
        refreshed = credential_entry(task_id, {"token": "transient-token-2"})
        assert client.post(path, json=body(task_id, [refreshed]), headers=headers).status_code == 202

        # The blob is task-bound: a ciphertext minted for another task is rejected.
        other_task = credential_entry("other-task", {"token": "transient-token"})
        response = client.post(path, json=body(task_id, [other_task]), headers=headers)
        assert response.status_code == 422, response.text

        # Unknown source slugs are rejected instead of silently falling back.
        ghost = credential_entry("ghost-task", {"token": "x"})
        ghost["source_slug"] = "ghost-system"
        response = client.post(path, json=body("ghost-task", [ghost]), headers=headers)
        assert response.status_code == 422, response.text

        # Credential payload must match the declared auth type.
        bad_payload = credential_entry("bad-payload", {"username": "u", "password": "p"})
        response = client.post(path, json=body("bad-payload", [bad_payload]), headers=headers)
        assert response.status_code == 422, response.text

        # Without credentials the request stays a plain direct task.
        assert client.post(path, json=body("plain-task"), headers=headers).status_code == 202

    async def verify():
        async with sessions() as session:
            key = a2a.a2a_task_key(f"integration:{integration_id}", task_id)
            overrides = await RunCredentialService(session).load_overrides(key)
            assert set(overrides) == {"external-system"}
            context = overrides["external-system"]
            # Refreshed token replaced the first one (retry semantics).
            assert context.payload == {"token": "transient-token-2"}
            assert context.owner_type == "run"
            assert context.auth_type == "bearer"
            rows = (await session.scalars(select(RunCredential).where(
                RunCredential.a2a_key == key))).all()
            assert len(rows) == 1
            # At rest the payload is server-encrypted, not plaintext.
            assert "transient-token" not in rows[0].encrypted_payload
            assert get_crypto_service().decrypt(rows[0].encrypted_payload) == {"token": "transient-token-2"}
            # Rejected tasks left no credentials behind.
            all_rows = (await session.scalars(select(RunCredential))).all()
            assert {row.a2a_key for row in all_rows} == {key}
            # The stored context is directly consumable by the runtime resolver.
            assert context.credential_id == f"run:{rows[0].id}"

    asyncio.run(verify())


def test_run_credential_ttl_expiry_and_lazy_purge(database):
    from datetime import timedelta

    from app.services.run_credential_service import RunCredentialInput, RunCredentialService

    sessions, _engine = database
    key = uuid4().hex

    async def store(ttl):
        async with sessions.begin() as session:
            await RunCredentialService(session).store(
                a2a_key=key,
                items=[RunCredentialInput(source_slug="s1", auth_type="bearer", payload={"token": "t"})],
                ttl=ttl,
            )

    # Fresh credential, then replaced by an already-expired one.
    asyncio.run(store(ttl=timedelta(hours=1)))
    asyncio.run(store(ttl=timedelta(hours=-1)))

    async def check():
        async with sessions() as session:
            service = RunCredentialService(session)
            assert await service.load_overrides(key) == {}
            rows = (await session.scalars(select(RunCredential))).all()
            assert rows == []
            assert await service.purge_expired() == 0

    asyncio.run(check())

    # Unexpired credentials survive and reload with the payload intact.
    asyncio.run(store(ttl=timedelta(hours=1)))

    async def reload():
        async with sessions() as session:
            service = RunCredentialService(session)
            overrides = await service.load_overrides(key)
            assert overrides["s1"].payload == {"token": "t"}

    asyncio.run(reload())


def test_a2a_on_behalf_user_runs_as_matched_portal_user(database, monkeypatch, caplog):
    """Use the asserted user's RBAC and fall back only when configured."""
    from unittest.mock import AsyncMock

    from app.api.v1.routers import a2a
    from app.core.config import Settings
    from app.core.exceptions import install_exception_handlers
    from app.services import bearer_authentication_service
    from app.services.assignment_integrations import AssignmentIntegrationsService
    from app.repositories.tenants_repo import AsyncTenantsRepository
    from app.workers import tasks_shadow_invocations

    sessions, _engine = database
    person_id, tenant_id, agent_id = uuid4(), uuid4(), uuid4()
    old_tenant_id = uuid4()
    dupe_a, dupe_b = uuid4(), uuid4()
    disabled_id, disabled_huid = uuid4(), uuid4()
    settings = Settings(DURABLE_RUNTIME_ENABLED=True)
    monkeypatch.setattr(a2a, "get_settings", lambda: settings)
    monkeypatch.setattr(bearer_authentication_service, "get_settings", lambda: settings)
    monkeypatch.setattr(bearer_authentication_service, "get_session_factory", lambda: sessions)
    monkeypatch.setattr(AsyncTenantsRepository, "get_platform_default", AsyncMock(return_value=SimpleNamespace(
        id=tenant_id, is_active=True, lifecycle_status="active",
    )))
    monkeypatch.setattr(a2a, "get_llm_client", lambda: None)
    monkeypatch.setattr(a2a.AgentService, "resolve_published_version", AsyncMock(
        return_value=SimpleNamespace(status="published"),
    ))
    monkeypatch.setattr(a2a.ShadowAgentService, "resolve_scope_context", AsyncMock())
    monkeypatch.setattr(tasks_shadow_invocations.execute_shadow_invocation, "delay", lambda *_: None)

    async def seed():
        async with sessions.begin() as session:
            await session.execute(text("INSERT INTO tenants (id) VALUES (:id)"), {"id": tenant_id})
            await session.execute(text("INSERT INTO tenants (id) VALUES (:id)"), {"id": old_tenant_id})
            await session.execute(text(
                "INSERT INTO users (id, login, email) VALUES "
                "(:person, 'onbehalf-person', 'ivanov@example.org'), "
                "(:disabled, 'onbehalf-disabled', 'petrov@example.org'), "
                "(:dupe_a, 'onbehalf-dupe-a', 'dupe@example.org'), "
                "(:dupe_b, 'onbehalf-dupe-b', 'dupe@example.org')"
            ), {"person": person_id, "disabled": disabled_id, "dupe_a": dupe_a, "dupe_b": dupe_b})
            session.add(UserTenants(user_id=person_id, tenant_id=tenant_id, is_default=True))
            await session.execute(text(
                "INSERT INTO agents (id, slug, name, execution_modes) "
                "VALUES (:id, 'data-agent', 'Data Agent', ARRAY['a2a'])"
            ), {"id": agent_id})
            # The matched user needs their own agent access: on-behalf-of runs
            # with the user's permissions, not the integration's.
            session.add(RbacRule(level="user", owner_user_id=person_id, owner_platform=False,
                                 resource_type="agent", resource_id=agent_id, effect="allow"))
            integration, _, token = await AssignmentIntegrationsService(session).issue_for_name(
                "OnBehalf", "Mail bot", "Operator", 1,
            )
            session.add(ExternalAssignmentIdentity(
                source=integration.source, external_id=str(disabled_huid), user_id=disabled_id,
            ))
            session.add(RbacRule(level="integration", owner_integration_id=integration.id,
                                 resource_type="agent", resource_id=agent_id, effect="allow"))
            await session.execute(text(
                "UPDATE users SET is_active = false WHERE login = 'onbehalf-disabled'"
            ))
            return integration.id, integration.source, token

    integration_id, source, token = asyncio.run(seed())

    api = FastAPI()
    install_exception_handlers(api)
    api.include_router(a2a.router, prefix="/api/v1")

    async def transaction_session():
        async with sessions() as session:
            yield session
            await session.commit()

    api.dependency_overrides[db_uow] = transaction_session
    api.dependency_overrides[db_session] = transaction_session

    def body(task_id, mail=None):
        payload = {"task_id": task_id, "conversation_id": "conv", "agent": "data-agent", "data": {}}
        if mail is not None:
            payload["user"] = {"mail": mail}
        return payload

    headers = {"Authorization": f"Bearer {token}"}

    async def move_runtime_owner_to_old_tenant():
        async with sessions.begin() as session:
            integration = await session.get(AssignmentIntegration, integration_id)
            membership = await session.scalar(select(UserTenants).where(
                UserTenants.user_id == integration.runtime_user_id,
            ))
            membership.tenant_id = old_tenant_id
            membership.is_tenant_admin = True

    with TestClient(api) as client:
        path = "/api/v1/a2a/tasks"
        # Matched mail (case-insensitive): the task belongs to the portal user.
        assert client.post(path, json=body("known", "IVANOV@example.org"), headers=headers).status_code == 202
        for payload, code in (
            (body("unknown", "ghost@example.org"), "a2a_user_unresolved"),
            (body("ambiguous", "dupe@example.org"), "a2a_user_unresolved"),
            ({**body("empty-user"), "user": {}}, "a2a_user_unresolved"),
            (body("disabled", "petrov@example.org"), "a2a_user_disabled"),
            ({
                **body("disabled-huid"),
                "user": {"clouds": str(disabled_huid), "mail": "ivanov@example.org"},
            }, "a2a_user_disabled"),
        ):
            rejected = client.post(path, json=payload, headers=headers)
            assert rejected.status_code == 403, rejected.text
            assert rejected.json()["code"] == code
        assert any(
            "a2a_initiator_unresolved" in message and "result=no_match decision=reject" in message
            and "user_fields=['mail']" in message and "user_mail='ghost@example.org'" in message
            for message in caplog.messages
        )
        monkeypatch.setattr(settings, "A2A_ALLOW_UNMATCHED_USER_FALLBACK", True)
        missing_huid = str(uuid4())
        for payload in (
            body("fallback-mail", "ghost@example.org"),
            {**body("fallback-huid"), "user": {"clouds": missing_huid, "name": "Extra metadata"}},
        ):
            accepted = client.post(path, json=payload, headers=headers)
            assert accepted.status_code == 202, accepted.text
        assert any(
            "result=missing_mail decision=use_integration" in message
            and "user_fields=['clouds', 'name']" in message and f"user_clouds='{missing_huid}'" in message
            and "Extra metadata" not in message
            for message in caplog.messages
        )
        for payload, code in (
            (body("ambiguous-fallback", "dupe@example.org"), "a2a_user_unresolved"),
            (body("disabled-fallback", "petrov@example.org"), "a2a_user_disabled"),
        ):
            rejected = client.post(path, json=payload, headers=headers)
            assert rejected.status_code == 403, rejected.text
            assert rejected.json()["code"] == code
        assert client.post(path, json=body("integration-owner"), headers=headers).status_code == 202
        asyncio.run(move_runtime_owner_to_old_tenant())
        planner = {"task_id": "no-user", "conversation_id": "conv", "data": {"text": "Проверь статус заявки"}}
        accepted = client.post(path, json=planner, headers=headers)
        assert accepted.status_code == 202, accepted.text
        assert client.get(f"{path}/no-user", headers=headers).json()["status"] == "queued"
        unavailable = client.post(path, json={
            **planner, "task_id": "missing-callback", "reply_to": {"id": source, "data": {"chat_id": "conv"}},
        }, headers=headers)
        assert unavailable.status_code == 503, unavailable.text
        assert unavailable.json()["code"] == "a2a_result_route_unavailable"
        # The owning integration can poll its on-behalf task.
        assert client.get(f"{path}/known", headers=headers).status_code == 200
        assert client.get(f"{path}/known", headers=headers).json()["status"] == "queued"

    async def verify():
        async with sessions() as session:
            integration = await session.get(AssignmentIntegration, integration_id)
            invocations = {
                row.a2a_context["task_id"]: row
                for row in (await session.scalars(select(ShadowInvocation))).all()
            }
            assert invocations["known"].user_id == person_id
            assert invocations["known"].a2a_context["on_behalf_of"] == str(person_id)
            integration_tasks = {"integration-owner", "fallback-mail", "fallback-huid"}
            assert set(invocations) == {"known"} | integration_tasks
            for task_id in integration_tasks:
                assert invocations[task_id].user_id == integration.runtime_user_id
                assert "on_behalf_of" not in invocations[task_id].a2a_context
            membership = await session.scalar(select(UserTenants).where(
                UserTenants.user_id == integration.runtime_user_id,
            ))
            assert membership.tenant_id == tenant_id
            assert not membership.is_tenant_admin
            runs = (await session.scalars(select(DurableRuntimeRun))).all()
            assert len(runs) == 1
            assert runs[0].owner_user_id == integration.runtime_user_id
            assert runs[0].request_payload["tenant_id"] == str(tenant_id)
            assert runs[0].request_payload["event_id"] == "no-user"

    asyncio.run(verify())


def test_a2a_user_token_credentials_are_accepted_and_stored(database, monkeypatch):
    """Personal tokens may pass run credentials too: the blob is keyed with
    the personal token and the override wins over that user's own stored
    credentials for the matched source."""
    from app.services.personal_access_token_service import PersonalAccessTokenService

    sessions, _engine = database
    person_id, tenant_id, agent_id, instance_id = uuid4(), uuid4(), uuid4(), uuid4()

    async def seed():
        async with sessions.begin() as session:
            await session.execute(text("INSERT INTO tenants (id) VALUES (:id)"), {"id": tenant_id})
            await session.execute(text(
                "INSERT INTO users (id, login, email) VALUES (:id, 'cred-personal', 'personal@example.org')"
            ), {"id": person_id})
            session.add(UserTenants(user_id=person_id, tenant_id=tenant_id, is_default=True))
            await session.execute(text(
                "INSERT INTO agents (id, slug, name, execution_modes) "
                "VALUES (:id, 'data-agent', 'Data Agent', ARRAY['a2a'])"
            ), {"id": agent_id})
            session.add(ToolInstance(
                id=instance_id, slug="external-system", name="External System",
                instance_kind="data", connector_type="mcp", placement="remote",
                domain="external", url="https://external.example", config={}, is_active=True,
            ))
            session.add(RbacRule(level="platform", owner_platform=True, resource_type="agent",
                                 resource_id=agent_id, effect="allow"))
            _, raw = await PersonalAccessTokenService(session).create(
                user_id=person_id, name="A2A", expires_days=1,
            )
            return raw

    personal = asyncio.run(seed())

    from unittest.mock import AsyncMock

    from app.api.v1.routers import a2a
    from app.core.config import Settings
    from app.core.exceptions import install_exception_handlers
    from app.services import bearer_authentication_service
    from app.services.a2a_run_token_crypto import encrypt_run_credential
    from app.services.run_credential_service import RunCredentialService
    from app.workers import tasks_shadow_invocations

    settings = Settings(DURABLE_RUNTIME_ENABLED=True, PAT_ENABLED=True)
    monkeypatch.setattr(a2a, "get_settings", lambda: settings)
    monkeypatch.setattr(bearer_authentication_service, "get_settings", lambda: settings)
    monkeypatch.setattr(bearer_authentication_service, "get_session_factory", lambda: sessions)
    monkeypatch.setattr("app.services.personal_access_token_service.get_settings", lambda: settings)
    monkeypatch.setattr(a2a, "get_llm_client", lambda: None)
    monkeypatch.setattr(a2a.AgentService, "resolve_published_version", AsyncMock(
        return_value=SimpleNamespace(status="published"),
    ))
    monkeypatch.setattr(a2a.ShadowAgentService, "resolve_scope_context", AsyncMock())
    monkeypatch.setattr(tasks_shadow_invocations.execute_shadow_invocation, "delay", lambda *_: None)

    api = FastAPI()
    install_exception_handlers(api)
    api.include_router(a2a.router, prefix="/api/v1")

    async def transaction_session():
        async with sessions() as session:
            yield session
            await session.commit()

    api.dependency_overrides[db_uow] = transaction_session
    api.dependency_overrides[db_session] = transaction_session

    task_id = "personal-cred-task"
    blob = encrypt_run_credential(bearer_token=personal, task_id=task_id, payload={"token": "user-run-token"})
    headers = {"Authorization": f"Bearer {personal}"}

    with TestClient(api) as client:
        path = "/api/v1/a2a/tasks"
        body = {
            "task_id": task_id, "conversation_id": "conv", "agent": "data-agent", "data": {},
            "user": {"mail": "unmatched@example.org"},
            "credentials": [{"source_slug": "external-system", "auth_type": "bearer", "token": blob}],
        }
        assert client.post(path, json=body, headers=headers).status_code == 202
        # A blob minted with another caller's key is rejected for this principal.
        foreign = encrypt_run_credential(bearer_token="foreign-token", task_id=task_id, payload={"token": "x"})
        body["credentials"] = [{"source_slug": "external-system", "auth_type": "bearer", "token": foreign}]
        body["task_id"] = task_id + "-foreign"
        response = client.post(path, json=body, headers=headers)
        assert response.status_code == 422, response.text

    async def verify():
        async with sessions() as session:
            key = a2a.a2a_task_key(f"user:{person_id}", task_id)
            overrides = await RunCredentialService(session).load_overrides(key)
            assert set(overrides) == {"external-system"}
            assert overrides["external-system"].payload == {"token": "user-run-token"}
            assert overrides["external-system"].owner_type == "run"
            invocation = (await session.scalars(select(ShadowInvocation).where(
                ShadowInvocation.a2a_key == key))).one()
            assert invocation.user_id == person_id
            assert "run_credential" not in invocation.a2a_context

    asyncio.run(verify())
