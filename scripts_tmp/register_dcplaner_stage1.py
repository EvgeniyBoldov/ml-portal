"""Stage 1: register dcplaner-mcp ToolInstance (direct mode) + platform bearer credential + probe.

Run inside the api container:
    docker compose exec -T api python /tmp/register_dcplaner_stage1.py
"""
import asyncio
import json

from app.core.db import get_session_factory
from app.services.tool_instance_service import ToolInstanceService
from app.services.credential_service import CredentialService
from app.services.tool_discovery_service import ToolDiscoveryService

SLUG = "dcplaner-mcp"
NAME = "dcplaner MCP"
URL = "http://192.168.220.128:8005/api/v1/mcp"
TOKEN = "0skWJJ5dTBcxxONQ05jb3XN_yZo5BsNiCYWd5yoOUGY"


async def main() -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        svc = ToolInstanceService(session)

        # 1) ToolInstance: mcp connector, remote placement, direct connection mode.
        existing = await svc.repo.get_by_slug(SLUG)
        if existing:
            print(f"instance already exists: id={existing.id} mode={existing.mcp_connection_mode}")
            instance = existing
        else:
            instance = await svc.create_instance(
                slug=SLUG,
                name=NAME,
                instance_kind="service",
                connector_type="mcp",
                placement="remote",
                url=URL,
                description="Внешний MCP-сервер dcplaner (планирование работ филд-инженеров).",
                mcp_connection_mode="direct",
            )
            await session.commit()
            print(f"created instance: id={instance.id} mode={instance.mcp_connection_mode} url={instance.url}")

        # 2) Platform bearer credential (static transport auth).
        cred_svc = CredentialService(session)
        creds, _total = await cred_svc.list_credentials(instance_id=instance.id)
        active = [c for c in creds if c.is_active and c.owner_platform]
        if active:
            print(f"platform credential already present: id={active[0].id} auth_type={active[0].auth_type}")
        else:
            cred = await cred_svc.create_credentials(
                instance_id=instance.id,
                auth_type="bearer",
                payload={"access_token": TOKEN},
                owner_platform=True,
            )
            await session.commit()
            print(f"created platform credential: id={cred.id} auth_type={cred.auth_type}")

        # 3) Probe the provider through the direct-auth discovery path.
        discovery = ToolDiscoveryService(session)
        probe = await discovery.probe_mcp_provider(instance.id)
        print("probe result:")
        print(json.dumps(probe, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())