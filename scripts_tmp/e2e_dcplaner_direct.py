"""E2E: dcplaner direct MCP execution with per-chat X-Action-Token.

Simulates the Telegram-bot flow end-to-end inside the api container:
1. Store a run-scoped credential (source_slug=dcplaner-mcp, auth_type=token,
   payload={"token": ..., "header": "X-Action-Token"}) like A2A admission does.
2. Load overrides via RunCredentialService (as chat_turn_orchestrator does).
3. Resolve the execution graph via OperationRouter.
4. Execute dcplaner operations through DirectOperationExecutor.

Run inside the api container:
    docker compose exec -T api python /tmp/e2e_dcplaner_direct.py
"""
import asyncio
import json
import uuid

from app.core.db import get_session_factory
from app.agents.context import ToolCall, ToolContext, RuntimeDependencies
from app.agents.operation_executor import DirectOperationExecutor
from app.agents.operation_router import OperationRouter
from app.services.run_credential_service import RunCredentialInput, RunCredentialService

COLLECTION_ID = uuid.UUID("5e53f658-396a-438e-966f-f26f6e5d9afc")  # dcplaner (api)
USER_ID = uuid.UUID("a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11")  # admin
TENANT_ID = uuid.UUID("a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a01")  # Default
A2A_KEY = "e2e-dcplaner-test-key"
PROVIDER_SLUG = "dcplaner-mcp"
ACTION_TOKEN = "e2e-test-action-token-001"


def _preview(value, limit=500):
    text = json.dumps(value, ensure_ascii=False)
    return text[:limit] + ("..." if len(text) > limit else "")


async def main() -> None:
    session_factory = get_session_factory()

    # 1) Store run credential (A2A admission simulation).
    async with session_factory() as session:
        await RunCredentialService(session).store(
            a2a_key=A2A_KEY,
            items=[
                RunCredentialInput(
                    source_slug=PROVIDER_SLUG,
                    auth_type="token",
                    payload={"token": ACTION_TOKEN, "header": "X-Action-Token"},
                )
            ],
        )
        await session.commit()
    print(f"[1] stored run credential for a2a_key={A2A_KEY}")

    # 2) Load overrides (chat_turn_orchestrator simulation).
    async with session_factory() as session:
        overrides = await RunCredentialService(session).load_overrides(A2A_KEY)
    print(f"[2] loaded overrides: {list(overrides)}")
    for slug, o in overrides.items():
        print(f"    {slug}: auth_type={o.auth_type} header={o.payload.get('header')} "
              f"token={o.payload.get('token', '')[:8]}...")

    # 3) Resolve execution graph.
    async with session_factory() as session:
        router = OperationRouter(session)
        result = await router.resolve(
            user_id=USER_ID,
            tenant_id=TENANT_ID,
            default_collection_allow=True,
            collection_ids={str(COLLECTION_ID)},
        )
    graph = result.execution_graph
    dcplaner_bindings = [
        slug for slug in graph.bindings if slug.startswith("collection.dcplaner.")
    ]
    print(f"[3] graph bindings: {len(graph.bindings)}; dcplaner: {dcplaner_bindings}")

    # 4) Build ctx and execute operations.
    ctx = ToolContext(
        tenant_id=TENANT_ID,
        user_id=USER_ID,
        extra={
            "run_credential_overrides": overrides,
            "runtime_deps": RuntimeDependencies(
                session_factory=session_factory,
                execution_graph=graph,
            ),
            "run_id": "e2e-dcplaner-run",
            "runtime_active_tool_call_id": "e2e-call",
        },
    )

    executor = DirectOperationExecutor()
    failures = 0
    try:
        # ping — no arguments.
        r = await executor.execute(
            ToolCall(id="c1", tool_name="collection.dcplaner.ping", arguments={}), ctx
        )
        print(f"\n[ping] success={r.success}")
        print(f"  data={_preview(r.data, 300)}")
        if r.error:
            failures += 1
            print(f"  error={r.error[:400]}")

        # search_job_cards — collection_slug must be stripped before sending.
        # dcplaner returns nothing for empty filters; a query is required.
        r = await executor.execute(
            ToolCall(
                id="c2",
                tool_name="collection.dcplaner.search_job_cards",
                arguments={
                    "collection_slug": "dcplaner",
                    "filters": {"query": "Работа", "limit": 2},
                },
            ),
            ctx,
        )
        print(f"\n[search_job_cards] success={r.success}")
        print(f"  data={_preview(r.data, 700)}")
        if r.error:
            failures += 1
            print(f"  error={r.error[:400]}")

        # search_time_slots — filters payload with a query-free filter set.
        r = await executor.execute(
            ToolCall(
                id="c3",
                tool_name="collection.dcplaner.search_time_slots",
                arguments={
                    "collection_slug": "dcplaner",
                    "filters": {"status": ["Готово"], "limit": 2},
                },
            ),
            ctx,
        )
        print(f"\n[search_time_slots] success={r.success}")
        print(f"  data={_preview(r.data, 700)}")
        if r.error:
            failures += 1
            print(f"  error={r.error[:400]}")
    finally:
        await executor.aclose()

    # Cleanup: drop the test run credential row.
    async with session_factory() as session:
        from sqlalchemy import delete
        from app.models.run_credential import RunCredential
        await session.execute(delete(RunCredential).where(RunCredential.a2a_key == A2A_KEY))
        await session.commit()
    print("\n[cleanup] test run credential removed")

    print(f"\nRESULT: {'PASS' if failures == 0 else f'FAIL ({failures} errors)'}")


if __name__ == "__main__":
    asyncio.run(main())