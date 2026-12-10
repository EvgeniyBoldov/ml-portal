from datetime import datetime, timedelta, timezone
import re
from uuid import UUID, uuid4

from sqlalchemy import func, select, text

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.bearer_tokens import issue_token, token_matches
from app.models.assignment_integration import AssignmentIntegration, AssignmentIntegrationToken
from app.models.tenant import UserTenants
from app.models.user import Users
from app.repositories.tenants_repo import AsyncTenantsRepository
from app.repositories.assignment_integrations import AssignmentIntegrationsRepository

TOKEN_PREFIX = "mlp_int_"
TOKEN_PATTERN = re.compile(r"mlp_int_([0-9a-f]{32})\.[A-Za-z0-9_-]{43}\Z")


class DuplicateIntegrationSource(ValueError):
    pass


class IntegrationRuntimeOwnerUnavailable(ValueError):
    pass


class AssignmentIntegrationsService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = AssignmentIntegrationsRepository(session)

    async def _issue(
        self, integration_id: UUID, name: str, expires_days: int | None,
    ) -> tuple[AssignmentIntegrationToken, str]:
        token_id, raw, digest = issue_token(TOKEN_PREFIX)
        expires = datetime.now(timezone.utc) + timedelta(days=expires_days) if expires_days else None
        token = AssignmentIntegrationToken(
            id=token_id, integration_id=integration_id, name=name, token_hash=digest,
            token_prefix=raw[:20], expires_at=expires, is_active=True,
        )
        self.session.add(token)
        await self.session.flush()
        await self.session.refresh(token)
        return token, raw

    async def issue_for_name(
        self, name: str, description: str, requested_by: str, expires_days: int | None,
    ) -> tuple[AssignmentIntegration, AssignmentIntegrationToken, str]:
        await self.session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:name, 0))"),
                                   {"name": f"integration-token:{name.lower()}"})
        matches = (await self.session.scalars(select(AssignmentIntegration).where(
            func.lower(AssignmentIntegration.name) == name.lower(),
        ).limit(2))).all()
        if len(matches) > 1:
            raise DuplicateIntegrationSource("Имя интеграции должно быть уникальным")
        integration = matches[0] if matches else AssignmentIntegration(name=name, source=uuid4().hex)
        if matches and not integration.is_active:
            raise ValueError("Интеграция отключена")
        self.session.add(integration)
        await self.session.flush()
        token, raw = await self._issue(integration.id, name, expires_days)
        token.description = description
        token.requested_by = requested_by
        return integration, token, raw

    async def ensure_runtime_owner(self, integration: AssignmentIntegration) -> tuple[UUID, UUID]:
        # The execution ledger requires a user FK. This account has no login credentials.
        row = await self.session.scalar(select(AssignmentIntegration).where(
            AssignmentIntegration.id == integration.id,
        ).with_for_update().execution_options(populate_existing=True))
        if row is None or not row.is_active:
            raise IntegrationRuntimeOwnerUnavailable("Integration is inactive")
        tenant = await AsyncTenantsRepository(self.session).get_platform_default()
        if tenant is None or not tenant.is_active or tenant.lifecycle_status == "deprecated":
            raise IntegrationRuntimeOwnerUnavailable("Integration requires an active default tenant")

        owner_id = row.runtime_user_id
        if owner_id is None:
            owner = Users(login=f"@integration:{row.id}", auth_provider="integration")
            self.session.add(owner)
            await self.session.flush()
            owner_id = row.runtime_user_id = owner.id
        else:
            owner = await self.session.get(Users, owner_id)
            if owner is None or owner.auth_provider != "integration" or not owner.is_enabled:
                raise IntegrationRuntimeOwnerUnavailable("Integration runtime account is unavailable")

        membership = await self.session.scalar(select(UserTenants).where(UserTenants.user_id == owner_id))
        if membership is None:
            self.session.add(UserTenants(user_id=owner_id, tenant_id=tenant.id, is_default=True))
        elif membership.tenant_id != tenant.id:
            membership.tenant_id = tenant.id
            membership.is_default = True
            membership.is_tenant_admin = False
            membership.is_data_editor = False
        await self.session.flush()
        return owner_id, tenant.id

    async def revoke(self, token: AssignmentIntegrationToken) -> None:
        token.is_active = False
        await self.session.flush()

    async def authenticate(self, raw: str) -> AssignmentIntegration | None:
        match = TOKEN_PATTERN.fullmatch(raw)
        if match is None:
            return None
        token = await self.session.get(AssignmentIntegrationToken, UUID(hex=match[1]))
        now = datetime.now(timezone.utc)
        if (
            token is None or not token.is_active
            or (token.expires_at is not None and token.expires_at <= now)
            or not token_matches(raw, token.token_hash)
        ):
            return None
        integration = await self.session.get(AssignmentIntegration, token.integration_id)
        if integration is None or not integration.is_active:
            return None
        token.last_used_at = now
        return integration
