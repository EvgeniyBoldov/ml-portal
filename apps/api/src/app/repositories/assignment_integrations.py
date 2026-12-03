from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.assignment_integration import AssignmentIntegration, AssignmentIntegrationToken


class AssignmentIntegrationsRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def by_source(self, source: str) -> AssignmentIntegration | None:
        return await self.session.scalar(select(AssignmentIntegration).where(AssignmentIntegration.source == source))

    async def list_integrations(self) -> list[AssignmentIntegration]:
        return list(await self.session.scalars(select(AssignmentIntegration).order_by(AssignmentIntegration.name)))

    async def list_tokens(self) -> list[AssignmentIntegrationToken]:
        return list(await self.session.scalars(
            select(AssignmentIntegrationToken).order_by(AssignmentIntegrationToken.created_at.desc()),
        ))
