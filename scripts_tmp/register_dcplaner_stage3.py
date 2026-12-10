"""Stage 3: onboard dcplaner-mcp provider (probe + scoped rescan + enable tools in runtime).

Run inside the api container:
    docker compose exec -T api python /tmp/register_dcplaner_stage3.py
"""
import asyncio
import json

from app.core.db import get_session_factory
from app.services.tool_instance_service import ToolInstanceService
from app.services.tool_discovery_service import ToolDiscoveryService

PROVIDER_SLUG = "dcplaner-mcp"


async def main() -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        svc = ToolInstanceService(session)
        provider = await svc.repo.get_by_slug(PROVIDER_SLUG)
        if provider is None:
            raise SystemExit(f"provider '{PROVIDER_SLUG}' not found")

        discovery = ToolDiscoveryService(session)
        result = await discovery.onboard_mcp_provider(
            provider_instance_id=provider.id,
            enable_all_in_runtime=True,
            include_local=False,
        )
        await session.commit()
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())