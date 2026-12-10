"""Stage 4: bind dcplaner collection to dcplaner-expert agent + publish version 1.

Run inside the api container:
    docker compose exec -T api python /tmp/register_dcplaner_stage4.py
"""
import asyncio

from app.core.db import get_session_factory
from app.services.agent_service import AgentService

AGENT_SLUG = "dcplaner-expert"
COLLECTION_ID = "5e53f658-396a-438e-966f-f26f6e5d9afc"  # dcplaner (api)


async def main() -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        svc = AgentService(session)

        from sqlalchemy import select
        from app.models.agent import Agent
        result = await session.execute(select(Agent).where(Agent.slug == AGENT_SLUG))
        agent = result.scalar_one_or_none()
        if agent is None:
            raise SystemExit(f"agent '{AGENT_SLUG}' not found")
        print(f"agent: id={agent.id} current_version_id={agent.current_version_id} allowed={agent.allowed_collection_ids}")

        # 1) Bind the collection.
        import uuid as _uuid
        await svc.update_agent(
            agent.id,
            allowed_collection_ids=[_uuid.UUID(COLLECTION_ID)],
        )
        await session.commit()
        print(f"bound collection {COLLECTION_ID}")

        # 2) Publish version 1 (draft -> published) and set it as current.
        from app.models.agent_version import AgentVersion
        vres = await session.execute(
            select(AgentVersion).where(AgentVersion.agent_id == agent.id).order_by(AgentVersion.version)
        )
        version = vres.scalars().first()
        if version is None:
            raise SystemExit("no agent version found")
        print(f"version: id={version.id} v={version.version} status={version.status}")
        if version.status != "published":
            await svc.publish_version(version.id)
            await session.commit()
            print("version published")
        await svc.set_current_version(agent.id, version.id)
        await session.commit()

        await session.refresh(agent)
        print(f"final: current_version_id={agent.current_version_id} allowed={agent.allowed_collection_ids}")


if __name__ == "__main__":
    asyncio.run(main())