"""
PermissionService — unified RBAC resolution.

Single data source: RbacRule (flat, UUID-based, owner-bound).
Resolution priority: user > tenant > platform.
Default for unresolved resources: deny.

Runtime consumers use EffectivePermissions dataclass — interface unchanged.
"""
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.assignment_integration import AssignmentIntegration
from app.models.user import Users
from app.repositories.rbac_repository import RbacRuleRepository

logger = get_logger(__name__)


@dataclass
class EffectivePermissions:
    """Result of permission resolution for user/tenant context.

    Tool-level RBAC is intentionally absent: runtime access to operations is
    derived from collection access (agent → allowed_collections → data_instance
    → mcp → discovered tools). See architectural note in docs.
    """
    # instance_slug -> is_allowed
    instance_permissions: Dict[str, bool] = field(default_factory=dict)
    # agent_slug -> is_allowed
    agent_permissions: Dict[str, bool] = field(default_factory=dict)
    # collection_slug -> is_allowed
    collection_permissions: Dict[str, bool] = field(default_factory=dict)
    # RBAC denied reasons: resource -> reason
    denied_reasons: Dict[str, str] = field(default_factory=dict)
    # default fallback behavior for unresolved collection permissions
    default_collection_allow: bool = False
    integration_only: bool = False


    def is_agent_allowed(self, agent_slug: str) -> bool:
        """Check if agent is allowed. Default is denied."""
        return self.agent_permissions.get(agent_slug, False)

    def is_collection_allowed(self, collection_slug: str) -> bool:
        """Check if collection is allowed."""
        return self.collection_permissions.get(collection_slug, self.default_collection_allow)

    
    def get_allowed_instances(self) -> List[str]:
        """Get list of allowed instance slugs"""
        return [slug for slug, allowed in self.instance_permissions.items() if allowed]
    
    def get_denied_instances(self) -> List[str]:
        """Get list of denied instance slugs"""
        return [slug for slug, allowed in self.instance_permissions.items() if not allowed]
    
    def get_allowed_agents(self) -> List[str]:
        """Get list of allowed agent slugs"""
        return [slug for slug, allowed in self.agent_permissions.items() if allowed]
    
    def get_denied_agents(self) -> List[str]:
        """Get list of denied agent slugs"""
        return [slug for slug, allowed in self.agent_permissions.items() if not allowed]
    
    
# ── Slug lookup helpers (batch) ──────────────────────────────────────────

_RESOURCE_SLUG_MODELS = {
    "agent": ("app.models.agent", "Agent"),
    "instance": ("app.models.tool_instance", "ToolInstance"),
    "collection": ("app.models.collection", "Collection"),
}


async def _batch_resolve_slugs(
    session: AsyncSession,
    resource_type: str,
    resource_ids: set[UUID],
) -> Dict[UUID, str]:
    """Resolve resource UUIDs → slugs in a single query."""
    if not resource_ids:
        return {}
    entry = _RESOURCE_SLUG_MODELS.get(resource_type)
    if not entry:
        return {}
    import importlib
    mod = importlib.import_module(entry[0])
    model = getattr(mod, entry[1])
    stmt = select(model.id, model.slug).where(model.id.in_(resource_ids))
    result = await session.execute(stmt)
    return {row[0]: row[1] for row in result.all()}


async def _batch_resolve_resource_targets(
    session: AsyncSession,
    resource_type: str,
    resource_ids: set[UUID],
) -> Dict[UUID, Tuple[str, str]]:
    """Resolve RBAC resource ids to logical runtime targets.

    Runtime RBAC consumes collection permissions by collection slug, but the
    admin RBAC surface historically stored collection-like resources as
    ``resource_type='instance'`` bound to ``Collection.id``. Support both:
    - ``collection`` -> collection slug
    - legacy ``instance`` + Collection.id -> collection slug
    - true ``instance`` + ToolInstance.id -> instance slug
    """
    if not resource_ids:
        return {}

    if resource_type == "instance":
        collection_slugs = await _batch_resolve_slugs(session, "collection", resource_ids)
        unresolved = {rid for rid in resource_ids if rid not in collection_slugs}
        instance_slugs = await _batch_resolve_slugs(session, "instance", unresolved)
        resolved: Dict[UUID, Tuple[str, str]] = {
            rid: (slug, "collection") for rid, slug in collection_slugs.items()
        }
        resolved.update({
            rid: (slug, "instance") for rid, slug in instance_slugs.items()
        })
        return resolved

    slugs = await _batch_resolve_slugs(session, resource_type, resource_ids)
    return {rid: (slug, resource_type) for rid, slug in slugs.items()}


class PermissionService:
    """
    Unified RBAC resolution service.

    Data source: RbacRule (flat rules with user > tenant > platform priority).
    No more PermissionSet — all access control goes through RbacRule.
    """

    def __init__(self, session: AsyncSession):
        self.session = session
        self.rule_repo = RbacRuleRepository(session)

    async def resolve_permissions(
        self,
        user_id: Optional[UUID] = None,
        tenant_id: Optional[UUID] = None,
        *,
        default_collection_allow: bool = False,
    ) -> EffectivePermissions:
        """
        Resolve effective permissions from RbacRule.

        Priority: user > tenant > platform > default deny.

        Tool-level RBAC is not part of this contract.
        """
        integration_account = None
        if user_id is not None:
            integration_account = (await self.session.execute(
                select(AssignmentIntegration.id, AssignmentIntegration.is_active)
                .select_from(Users)
                .outerjoin(AssignmentIntegration, AssignmentIntegration.runtime_user_id == Users.id)
                .where(Users.id == user_id, Users.auth_provider == "integration")
            )).one_or_none()
        effective = EffectivePermissions(
            default_collection_allow=default_collection_allow and integration_account is None,
            integration_only=integration_account is not None,
        )
        resolved = {}
        if integration_account is not None:
            integration_id, is_active = integration_account
            if is_active:
                for rule in await self.rule_repo.list_by_integration(integration_id):
                    resolved[rule.resource_type, rule.resource_id] = (rule.effect, "integration")
        else:
            platform_rules = await self.rule_repo.list_platform_rules()
            tenant_rules = await self.rule_repo.list_by_tenant(tenant_id) if tenant_id else []
            user_rules = await self.rule_repo.list_by_user(user_id) if user_id else []
            for level, rules in (("platform", platform_rules), ("tenant", tenant_rules), ("user", user_rules)):
                for rule in rules:
                    resolved[rule.resource_type, rule.resource_id] = (rule.effect, level)

        # Batch-resolve slugs per resource type
        ids_by_type: Dict[str, set] = {}
        for (rtype, rid) in resolved:
            ids_by_type.setdefault(rtype, set()).add(rid)

        slug_maps: Dict[str, Dict[UUID, Tuple[str, str]]] = {}
        for rtype, ids in ids_by_type.items():
            slug_maps[rtype] = await _batch_resolve_resource_targets(
                self.session, rtype, ids
            )

        # Apply resolved effects to EffectivePermissions
        for (rtype, rid), (effect, level) in resolved.items():
            resolved_target = slug_maps.get(rtype, {}).get(rid)
            if not resolved_target:
                continue
            slug, logical_resource_type = resolved_target

            is_allowed = effect == "allow"

            if logical_resource_type == "instance":
                effective.instance_permissions[slug] = is_allowed
            elif logical_resource_type == "agent":
                effective.agent_permissions[slug] = is_allowed
            elif logical_resource_type == "collection":
                effective.collection_permissions[slug] = is_allowed

            if not is_allowed:
                effective.denied_reasons[slug] = (
                    f"Denied by RBAC rule ({level} level)"
                )

        logger.debug(
            f"Resolved permissions for user={user_id}, tenant={tenant_id}: "
            f"instances: allowed={len(effective.get_allowed_instances())}, "
            f"denied={len(effective.get_denied_instances())}; "
            f"agents: allowed={len(effective.get_allowed_agents())}, "
            f"denied={len(effective.get_denied_agents())}; "
            f"collections: {len(effective.collection_permissions)} rules"
        )

        return effective

