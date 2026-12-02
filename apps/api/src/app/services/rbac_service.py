"""
RBAC Service v3 — flat business logic for RbacRule (no policy container).

Handles:
- CRUD for RbacRule (individual access rules with direct owner binding)
- check_access(user_id, tenant_id, resource_type, resource_id) → allow/deny
- Auto-creation of platform deny rules when resources are created
- Enriched rule listing with resource names
"""
from __future__ import annotations
from typing import Optional, List, Dict, Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundError, RbacRuleNotFoundError, RbacRuleDuplicateError, ValidationError
from app.models.assignment_integration import AssignmentIntegration
from app.models.rbac import RbacRule, RbacLevel, ResourceType, RbacEffect
from app.models.tenant import Tenants
from app.repositories.rbac_repository import RbacRuleRepository
from app.repositories.users_repo import AsyncUsersRepository
from app.schemas.rbac import AccessDecisionLayer, ExplainAccessRequest, ExplainAccessResponse
from app.core.logging import get_logger

logger = get_logger(__name__)


class RbacService:
    """Service for flat RBAC operations (v3)."""

    def __init__(self, session: AsyncSession):
        self.session = session
        self.rule_repo = RbacRuleRepository(session)

    # ─── Rule CRUD ────────────────────────────────────────────────────

    async def get_rule(self, rule_id: UUID) -> RbacRule:
        rule = await self.rule_repo.get_by_id(rule_id)
        if not rule:
            raise RbacRuleNotFoundError(f"RBAC rule '{rule_id}' not found")
        return rule

    async def create_rule(
        self,
        level: str,
        resource_type: str,
        resource_id: UUID,
        effect: str,
        owner_user_id: Optional[UUID] = None,
        owner_tenant_id: Optional[UUID] = None,
        owner_platform: bool = False,
        created_by_user_id: Optional[UUID] = None,
        owner_integration_id: UUID | None = None,
    ) -> RbacRule:
        self._validate_owner_binding(
            level=level,
            owner_user_id=owner_user_id,
            owner_tenant_id=owner_tenant_id,
            owner_platform=owner_platform,
            owner_integration_id=owner_integration_id,
        )
        await self._validate_integration(owner_integration_id)
        await self._validate_resource_binding(resource_type, resource_id)

        rule = RbacRule(
            level=level,
            owner_user_id=owner_user_id,
            owner_tenant_id=owner_tenant_id,
            owner_platform=owner_platform,
            owner_integration_id=owner_integration_id,
            resource_type=resource_type,
            resource_id=resource_id,
            effect=effect,
            created_by_user_id=created_by_user_id,
        )
        try:
            result = await self.rule_repo.create(rule)
        except IntegrityError as exc:
            if owner_integration_id and getattr(exc.orig, "sqlstate", None) == "23505":
                raise RbacRuleDuplicateError("A rule already exists for this integration and resource") from exc
            raise
        owner_id = owner_integration_id or owner_user_id or owner_tenant_id
        owner = f"{level}:{owner_id}" if owner_id else level
        logger.info(
            f"Created RBAC rule: {owner}:{resource_type}:{resource_id}={effect}"
        )
        return result

    @staticmethod
    def _validate_owner_binding(
        *,
        level: str,
        owner_user_id: Optional[UUID],
        owner_tenant_id: Optional[UUID],
        owner_platform: Optional[bool],
        owner_integration_id: UUID | None = None,
    ) -> None:
        """Require the owner columns to match the rule's declared level."""
        bindings = {
            "platform": owner_platform is True,
            "tenant": owner_tenant_id is not None,
            "user": owner_user_id is not None,
            "integration": owner_integration_id is not None,
        }
        if level not in bindings:
            raise ValidationError("invalid_level")
        if not bindings[level] or sum(bindings.values()) != 1:
            raise ValidationError("invalid_owner_for_platform_level" if level == "platform" else f"{level}_owner_required")

    async def _validate_integration(self, integration_id: UUID | None) -> None:
        if integration_id is not None and await self.session.get(AssignmentIntegration, integration_id) is None:
            raise NotFoundError("Integration not found")

    async def update_rule(
        self,
        rule_id: UUID,
        level: Optional[str] = None,
        effect: Optional[str] = None,
        resource_type: Optional[str] = None,
        resource_id: Optional[UUID] = None,
        owner_user_id: Optional[UUID] = None,
        owner_tenant_id: Optional[UUID] = None,
        owner_platform: Optional[bool] = None,
        owner_integration_id: UUID | None = None,
    ) -> RbacRule:
        """Update rule fields and, when requested, its owner scope."""
        rule = await self.get_rule(rule_id)
        if getattr(rule, "lifecycle_status", "active") != "active":
            raise ValidationError("deprecated")

        owner_fields_sent = any(value is not None for value in (owner_user_id, owner_tenant_id, owner_platform, owner_integration_id))
        if level is None and owner_fields_sent:
            raise ValidationError("level_required_when_changing_owner")
        if level is not None:
            platform = level == "platform" if owner_platform is None else owner_platform
            self._validate_owner_binding(level=level, owner_user_id=owner_user_id,
                                         owner_tenant_id=owner_tenant_id, owner_platform=platform,
                                         owner_integration_id=owner_integration_id)
            await self._validate_integration(owner_integration_id)
            rule.owner_user_id = owner_user_id
            rule.owner_tenant_id = owner_tenant_id
            rule.owner_integration_id = owner_integration_id
            rule.owner_platform = platform
            rule.level = level
        next_resource_type = resource_type or rule.resource_type
        next_resource_id = resource_id or rule.resource_id
        await self._validate_resource_binding(next_resource_type, next_resource_id)

        if effect is not None:
            rule.effect = effect
        if resource_type is not None:
            rule.resource_type = resource_type
        if resource_id is not None:
            rule.resource_id = resource_id

        duplicate_stmt = select(RbacRule.id).where(
            RbacRule.id != rule.id,
            RbacRule.level == rule.level,
            RbacRule.owner_user_id == rule.owner_user_id,
            RbacRule.owner_tenant_id == rule.owner_tenant_id,
            RbacRule.owner_integration_id == rule.owner_integration_id,
            RbacRule.owner_platform == rule.owner_platform,
            RbacRule.resource_type == rule.resource_type,
            RbacRule.resource_id == rule.resource_id,
        )
        duplicate_id = (await self.session.execute(duplicate_stmt)).scalar_one_or_none()
        if duplicate_id is not None:
            raise RbacRuleDuplicateError("A rule already exists for this owner and resource")

        result = await self.rule_repo.update(rule)
        logger.info(
            f"Updated RBAC rule {rule_id}: level={rule.level}, effect={rule.effect}, resource_type={rule.resource_type}, resource_id={rule.resource_id}"
        )
        return result

    async def delete_rule(self, rule_id: UUID) -> None:
        rule = await self.get_rule(rule_id)
        await self.rule_repo.delete(rule)
        logger.info(f"Deleted RBAC rule {rule_id}")

    async def list_rules(
        self,
        *,
        level: Optional[str] = None,
        owner_user_id: Optional[UUID] = None,
        owner_tenant_id: Optional[UUID] = None,
        owner_platform: Optional[bool] = None,
        owner_integration_id: UUID | None = None,
        resource_type: Optional[str] = None,
        resource_id: Optional[UUID] = None,
        effect: Optional[str] = None,
        skip: int = 0,
        limit: int = 500,
        include_deprecated: bool = False,
    ) -> List[RbacRule]:
        rules = await self.rule_repo.list_all_rules(
            level=level,
            owner_user_id=owner_user_id,
            owner_tenant_id=owner_tenant_id,
            owner_platform=owner_platform,
            owner_integration_id=owner_integration_id,
            resource_type=resource_type,
            resource_id=resource_id,
            effect=effect,
            skip=skip,
            limit=limit,
        )
        if include_deprecated:
            return rules
        return [r for r in rules if getattr(r, "lifecycle_status", "active") != "deprecated"]

    # ─── Access Check ─────────────────────────────────────────────────

    async def check_access(
        self,
        user_id: UUID,
        tenant_id: UUID,
        resource_type: str,
        resource_id: UUID,
    ) -> str:
        """
        Deterministic access check: user → tenant → platform → deny.

        Returns 'allow' or 'deny'.
        """
        return await self.rule_repo.check_access(
            user_id, tenant_id, resource_type, resource_id
        )

    async def explain_access(self, request: ExplainAccessRequest) -> ExplainAccessResponse:
        if request.integration_id is not None:
            integration = await self.session.get(AssignmentIntegration, request.integration_id)
            if integration is None:
                raise NotFoundError("Integration not found")
            rules = await self.rule_repo.list_by_integration(integration.id) if integration.is_active else []
            rule = next((item for item in rules if item.resource_type == request.resource_type
                         and item.resource_id == request.resource_id), None)
            layer = AccessDecisionLayer(level="integration", owner_name=integration.name,
                                        rule_id=rule.id if rule else None, effect=rule.effect if rule else None)
            return ExplainAccessResponse(effect=layer.effect or RbacEffect.DENY,
                                         layers=[layer, AccessDecisionLayer(level="default", effect=RbacEffect.DENY)])
        tenant_id = request.tenant_id
        owner_names = {}
        if request.user_id is not None:
            users = AsyncUsersRepository(self.session)
            user = await users.get_by_id(request.user_id)
            if user is None:
                raise NotFoundError("User not found")
            owner_names[RbacLevel.USER] = user.login
            tenant_id = await users.get_default_tenant(user.id)

        if tenant_id is not None:
            tenant = await self.session.get(Tenants, tenant_id)
            if tenant is None:
                raise NotFoundError("Tenant not found")
            owner_names[RbacLevel.TENANT] = tenant.name

        layers = [
            AccessDecisionLayer(
                level=level.value,
                owner_name=owner_names.get(level),
                rule_id=rule.id if rule else None,
                effect=rule.effect if rule else None,
            )
            async for level, rule in self.rule_repo.iter_access_rules(
                request.user_id, tenant_id, request.resource_type.value, request.resource_id
            )
        ]
        layers.append(AccessDecisionLayer(level="default", effect=RbacEffect.DENY))
        effect = next(layer.effect for layer in layers if layer.effect is not None)
        return ExplainAccessResponse(effect=effect, layers=layers)

    # ─── Auto-create platform deny ────────────────────────────────────

    async def ensure_platform_deny(
        self,
        resource_type: str,
        resource_id: UUID,
    ) -> Optional[RbacRule]:
        """
        Ensure a platform deny rule exists for a resource.
        Called automatically when a new resource (agent, tool, etc.) is created.
        """
        existing = await self.rule_repo._find_platform_rule(resource_type, resource_id)
        if existing:
            return None

        rule = RbacRule(
            level=RbacLevel.PLATFORM.value,
            owner_platform=True,
            resource_type=resource_type,
            resource_id=resource_id,
            effect=RbacEffect.DENY.value,
        )
        result = await self.rule_repo.create(rule)
        logger.info(f"Auto-created platform deny for {resource_type}:{resource_id}")
        return result


    # ─── Enriched listing ─────────────────────────────────────────────

    async def list_enriched_rules(
        self,
        *,
        level: Optional[str] = None,
        owner_user_id: Optional[UUID] = None,
        owner_tenant_id: Optional[UUID] = None,
        owner_platform: Optional[bool] = None,
        owner_integration_id: UUID | None = None,
        resource_type: Optional[str] = None,
        resource_id: Optional[UUID] = None,
        effect: Optional[str] = None,
        skip: int = 0,
        limit: int = 500,
        include_deprecated: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        List rules with enriched data: owner info + resource names.
        """
        rules = await self.rule_repo.list_all_rules(
            level=level,
            owner_user_id=owner_user_id,
            owner_tenant_id=owner_tenant_id,
            owner_platform=owner_platform,
            owner_integration_id=owner_integration_id,
            resource_type=resource_type,
            resource_id=resource_id,
            effect=effect,
            skip=skip,
            limit=limit,
        )
        if not include_deprecated:
            rules = [r for r in rules if getattr(r, "lifecycle_status", "active") != "deprecated"]

        return await self._enrich_rules(rules)

    async def get_enriched_rule(self, rule_id: UUID) -> Dict[str, Any]:
        return (await self._enrich_rules([await self.get_rule(rule_id)]))[0]

    async def _enrich_rules(self, rules: list[RbacRule]) -> List[Dict[str, Any]]:
        from app.models.agent import Agent
        from app.models.tool_instance import ToolInstance
        from app.models.tool import Tool
        from app.models.collection import Collection
        from app.models.user import Users

        if not rules:
            return []

        # Collect resource IDs by type for batch loading
        resource_ids: Dict[str, set] = {
            "agent": set(), "tool": set(), "instance": set(),
            "collection": set(), "operation": set(),
        }
        owner_user_ids: set = set()
        owner_tenant_ids: set = set()
        integration_ids = {rule.owner_integration_id for rule in rules if rule.owner_integration_id}
        created_by_user_ids: set = set()

        for rule in rules:
            if rule.resource_type in resource_ids:
                resource_ids[rule.resource_type].add(rule.resource_id)
            if rule.owner_user_id:
                owner_user_ids.add(rule.owner_user_id)
            if rule.owner_tenant_id:
                owner_tenant_ids.add(rule.owner_tenant_id)
            if rule.created_by_user_id:
                created_by_user_ids.add(rule.created_by_user_id)

        name_map = await self._load_resource_name_map(
            resource_ids=resource_ids,
            agent_model=Agent,
            tool_model=Tool,
            instance_model=ToolInstance,
            collection_model=Collection,
        )

        # Batch load owner names
        owner_map: Dict[UUID, str] = {}

        if owner_tenant_ids:
            stmt = select(Tenants.id, Tenants.name).where(Tenants.id.in_(owner_tenant_ids))
            result = await self.session.execute(stmt)
            owner_map.update({row[0]: row[1] for row in result.all()})

        if owner_user_ids:
            stmt = select(Users.id, Users.login).where(Users.id.in_(owner_user_ids))
            result = await self.session.execute(stmt)
            owner_map.update({row[0]: row[1] for row in result.all()})

        if integration_ids:
            result = await self.session.execute(select(AssignmentIntegration.id, AssignmentIntegration.name).where(
                AssignmentIntegration.id.in_(integration_ids),
            ))
            owner_map.update(dict(result.all()))

        created_by_map: Dict[UUID, str] = {}
        if created_by_user_ids:
            stmt = select(Users.id, Users.login).where(Users.id.in_(created_by_user_ids))
            result = await self.session.execute(stmt)
            created_by_map.update({row[0]: row[1] for row in result.all()})

        # Build enriched response
        enriched = []
        for rule in rules:
            resource_info = name_map.get(rule.resource_type, {}).get(rule.resource_id, {})
            resource_name = resource_info.get("name") or resource_info.get("slug") or {
                "agent": "Агент",
                "tool": "Инструмент",
                "instance": "Данные",
                "collection": "Коллекция",
                "operation": "Операция",
            }.get(rule.resource_type, rule.resource_type)

            if rule.owner_platform:
                owner_name = "Platform"
            elif rule.owner_integration_id:
                owner_name = owner_map.get(rule.owner_integration_id, "Интеграция")
            elif rule.owner_user_id:
                owner_name = owner_map.get(rule.owner_user_id, "Пользователь")
            elif rule.owner_tenant_id:
                owner_name = owner_map.get(rule.owner_tenant_id, "Тенант")
            else:
                owner_name = "Unknown"

            enriched.append({
                "id": str(rule.id),
                "owner": {
                    "level": rule.level,
                    "name": owner_name,
                    "user_id": str(rule.owner_user_id) if rule.owner_user_id else None,
                    "tenant_id": str(rule.owner_tenant_id) if rule.owner_tenant_id else None,
                    "platform": rule.owner_platform,
                    "integration_id": str(rule.owner_integration_id) if rule.owner_integration_id else None,
                },
                "resource": {
                    "type": rule.resource_type,
                    "id": str(rule.resource_id),
                    "name": resource_name,
                    "slug": resource_info.get("slug"),
                },
                "effect": rule.effect,
                "lifecycle_status": rule.lifecycle_status,
                "created_at": rule.created_at.isoformat(),
                "created_by_user_id": str(rule.created_by_user_id) if rule.created_by_user_id else None,
                "created_by_name": created_by_map.get(rule.created_by_user_id) if rule.created_by_user_id else None,
            })

        return enriched

    async def _load_resource_name_map(
        self,
        *,
        resource_ids: Dict[str, set],
        agent_model: type,
        tool_model: type,
        instance_model: type,
        collection_model: type,
    ) -> Dict[str, Dict[UUID, Dict[str, Optional[str]]]]:
        name_map: Dict[str, Dict[UUID, Dict[str, Optional[str]]]] = {
            "agent": {},
            "tool": {},
            "instance": {},
            "collection": {},
            "operation": {},
        }

        name_map["agent"] = await self._load_name_map_by_ids(
            model=agent_model,
            ids=resource_ids["agent"],
        )
        name_map["tool"] = await self._load_name_map_by_ids(
            model=tool_model,
            ids=resource_ids["tool"],
        )
        # "instance" in UI is data resource. First resolve by collections;
        # then fallback to legacy connector ids for backward compatibility.
        instance_ids: set[UUID] = set(resource_ids["instance"])
        instance_name_map = await self._load_name_map_by_ids(
            model=collection_model,
            ids=instance_ids,
        )
        unresolved_instance_ids = {rid for rid in instance_ids if rid not in instance_name_map}
        if unresolved_instance_ids:
            legacy_instance_map = await self._load_name_map_by_ids(
                model=instance_model,
                ids=unresolved_instance_ids,
            )
            instance_name_map.update(legacy_instance_map)
        name_map["instance"] = instance_name_map
        name_map["collection"] = await self._load_name_map_by_ids(
            model=collection_model,
            ids=resource_ids["collection"],
        )
        # operation — no DB model yet, resolve later if needed

        return name_map

    async def _load_name_map_by_ids(
        self,
        *,
        model: type,
        ids: set[UUID],
    ) -> Dict[UUID, Dict[str, Optional[str]]]:
        if not ids:
            return {}

        stmt = select(model.id, model.name, model.slug).where(model.id.in_(ids))
        result = await self.session.execute(stmt)
        return {
            row[0]: {
                "name": row[1],
                "slug": row[2],
            }
            for row in result.all()
        }

    async def _validate_resource_binding(self, resource_type: str, resource_id: UUID) -> None:
        """
        Validate semantic binding for RBAC resources.
        "instance" is treated as data resource (Collection) in admin UI.
        """
        allowed_types = {ResourceType.AGENT.value, ResourceType.INSTANCE.value}
        if resource_type not in allowed_types:
            raise ValidationError(
                f"resource_type '{resource_type}' is not supported. Allowed: agent, instance"
            )

        if resource_type == ResourceType.AGENT.value:
            from app.models.agent import Agent

            exists_stmt = select(Agent.id).where(Agent.id == resource_id)
            exists = (await self.session.execute(exists_stmt)).scalar_one_or_none()
            if exists is None:
                raise ValidationError(
                    f"resource_id '{resource_id}' is not an agent for resource_type='agent'"
                )
            return

        from app.models.collection import Collection

        exists_stmt = select(Collection.id).where(Collection.id == resource_id)
        exists = (await self.session.execute(exists_stmt)).scalar_one_or_none()
        if exists is None:
            raise ValidationError(
                f"resource_id '{resource_id}' is not a data entity (collection) for resource_type='instance'"
            )
