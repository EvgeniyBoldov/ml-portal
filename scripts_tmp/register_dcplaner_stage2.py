"""Stage 2: create dcplaner data instance (api subtype, access_via dcplaner-mcp) + api collection.

Run inside the api container:
    docker compose exec -T api python /tmp/register_dcplaner_stage2.py
"""
import asyncio
import uuid

from app.core.db import get_session_factory
from app.services.tool_instance_service import ToolInstanceService
from app.services.collection_service import CollectionService

TENANT_ID = uuid.UUID("a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a01")  # Default tenant
PROVIDER_SLUG = "dcplaner-mcp"
DATA_SLUG = "dcplaner-api"
COLLECTION_SLUG = "dcplaner"
DCPLANER_URL = "http://192.168.220.128:8005/api/v1/mcp"


async def main() -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        svc = ToolInstanceService(session)

        provider = await svc.repo.get_by_slug(PROVIDER_SLUG)
        if provider is None:
            raise SystemExit(f"provider '{PROVIDER_SLUG}' not found — run stage 1 first")
        print(f"provider: id={provider.id} mode={provider.mcp_connection_mode}")

        # 1) Data instance: connector_type=data, subtype=api, remote, access_via -> provider.
        data_instance = await svc.repo.get_by_slug(DATA_SLUG)
        if data_instance:
            print(f"data instance already exists: id={data_instance.id}")
        else:
            data_instance = await svc.create_instance(
                slug=DATA_SLUG,
                name="dcplaner (API)",
                instance_kind="data",
                connector_type="data",
                connector_subtype="api",
                placement="remote",
                url=DCPLANER_URL,
                description="Данные dcplaner: карточки работ и тайм-слоты. Доступ через MCP-провайдер dcplaner-mcp.",
                access_via_instance_id=provider.id,
                config={"system": "dcplaner"},
            )
            await session.commit()
            print(f"created data instance: id={data_instance.id} subtype={data_instance.connector_subtype} access_via={data_instance.access_via_instance_id}")

        # Readiness check.
        is_ready, reason, semantic = await svc.evaluate_instance_readiness(data_instance)
        print(f"data instance readiness: ready={is_ready} reason={reason} semantic={semantic}")

        # 2) Collection of type 'api' bound to the data instance.
        col_svc = CollectionService(session)
        existing_col = await col_svc.get_by_slug(COLLECTION_SLUG)
        if existing_col:
            print(f"collection already exists: id={existing_col.id} type={existing_col.collection_type}")
        else:
            collection = await col_svc.create_collection(
                tenant_id=TENANT_ID,
                slug=COLLECTION_SLUG,
                name="dcplaner",
                fields=[],
                collection_type="api",
                data_instance_id=data_instance.id,
                source_contract={
                    "system": "dcplaner",
                    "description": "Карточки работ и тайм-слоты филд-инженеров DCPlanner.",
                },
            )
            await session.commit()
            print(f"created collection: id={collection.id} slug={collection.slug} type={collection.collection_type} data_instance_id={collection.data_instance_id}")


if __name__ == "__main__":
    asyncio.run(main())