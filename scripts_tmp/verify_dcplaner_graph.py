"""Verify: OperationRouter resolves dcplaner operations in direct mode.

Run inside the api container:
    docker compose exec -T api python /tmp/verify_dcplaner_graph.py
"""
import asyncio
import json
import uuid

from app.core.db import get_session_factory
from app.agents.operation_router import OperationRouter

AGENT_ID = uuid.UUID("9a1176fc-a2fc-4f88-ae81-d85d1951de6f")
COLLECTION_ID = uuid.UUID("5e53f658-396a-438e-966f-f26f6e5d9afc")
USER_ID = uuid.UUID("a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11")  # admin
TENANT_ID = uuid.UUID("a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a01")  # Default


async def main() -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        router = OperationRouter(session)
        result = await router.resolve(
            user_id=USER_ID,
            tenant_id=TENANT_ID,
            default_collection_allow=True,
            collection_ids={str(COLLECTION_ID)},
        )

        print(f"resolved_data_instances: {len(result.resolved_data_instances)}")
        for di in result.resolved_data_instances:
            print(f"  - {di.slug} collection={di.collection_slug} type={di.collection_type} provider={di.provider_instance_slug}")

        print(f"\nresolved_operations: {len(result.resolved_operations)}")
        for op in result.resolved_operations:
            t = op.target
            print(f"  - {op.operation_slug}")
            print(f"      provider={t.provider_instance_slug} url={t.provider_url}")
            print(f"      mcp_tool={t.mcp_tool_name} mode={t.mcp_connection_mode} cred_policy={t.credential_policy} has_creds={t.has_credentials}")

        print(f"\nmissing: collections={result.missing.collections} tools={result.missing.tools}")

        print(f"\nexecution_graph bindings: {len(result.execution_graph.bindings)}")
        for slug, binding in result.execution_graph.bindings.items():
            t = binding.target
            print(f"  - {slug}: mode={t.mcp_connection_mode} provider_url={t.provider_url}")


if __name__ == "__main__":
    asyncio.run(main())