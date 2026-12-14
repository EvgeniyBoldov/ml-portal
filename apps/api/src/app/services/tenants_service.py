"""
Async Tenants service for tenant management business logic
"""
from __future__ import annotations
from typing import List, Optional, Dict, Any
from sqlalchemy.ext.asyncio import AsyncSession
from app.repositories.tenants_repo import AsyncTenantsRepository
from app.repositories.model_registry_repo import AsyncModelRegistryRepository
from app.models.model_registry import ModelType, ModelStatus
from app.core.logging import get_logger
from app.services.memory_scope_preferences_service import MemoryScopePreferencesService
from app.models.tenant import UserTenants
from sqlalchemy import select
import inspect
import uuid

logger = get_logger(__name__)


class AsyncTenantsService:
    """Async service for tenant operations"""
    
    def __init__(self, session: AsyncSession):
        self.session = session
        self.repo = AsyncTenantsRepository(session)
        self.model_repo = AsyncModelRegistryRepository(session)

    @staticmethod
    def _enqueue_tenant_reconcile(tenant_id: str) -> None:
        try:
            from app.workers.tasks_rag_model_reconcile import reconcile_rag_statuses_for_embedding_model

            reconcile_rag_statuses_for_embedding_model.delay(None, tenant_id)
        except Exception as exc:
            logger.warning(
                "failed_to_enqueue_tenant_reconcile",
                extra={"tenant_id": tenant_id, "error": str(exc)},
            )
    
    async def get_tenant(self, tenant_id: str) -> Optional[Dict[str, Any]]:
        """Get tenant by ID"""
        tenant = await self.repo.get_by_id(uuid.UUID(tenant_id))
        if not tenant:
            return None
        
        return await self._build_tenant_response(tenant)
    

    async def list_tenants_page(
        self,
        *,
        page: int,
        size: int,
        search: str | None = None,
        is_active: bool | None = None,
        include_deprecated: bool = False,
    ) -> tuple[List[Dict[str, Any]], int]:
        tenants, total = await self.repo.list_page(
            page=page,
            size=size,
            search=search,
            is_active=is_active,
            include_deprecated=include_deprecated,
        )
        global_embed = await self.model_repo.get_global_by_type(ModelType.EMBEDDING)
        global_rerank = await self.model_repo.get_global_by_type(ModelType.RERANKER)
        items = [
            await self._build_tenant_response(
                tenant,
                global_embed=global_embed,
                global_rerank=global_rerank,
            )
            for tenant in tenants
        ]
        return items, total
    
    async def create_tenant(self, tenant_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Create new tenant"""
        # Validate required fields
        if not tenant_data.get("name"):
            raise ValueError("Tenant name is required")
        if await self.repo.get_by_name(tenant_data["name"]):
            raise ValueError("tenant_name_already_exists")
        admin_user_ids = tenant_data.pop("tenant_admin_user_ids", [])
        tenant_data["memory_scope_keys"] = await MemoryScopePreferencesService(self.session).validate_keys(
            tenant_data.get("memory_scope_keys", []),
        )
        
        # Map extra_embed_model to embedding_model_alias for backward compatibility
        if "extra_embed_model" in tenant_data:
            tenant_data["embedding_model_alias"] = tenant_data.pop("extra_embed_model") or None
            
        # Validate models if provided
        if "embedding_model_alias" in tenant_data:
            await self.validate_tenant_models(tenant_data.get("embedding_model_alias"))
        
        tenant = await self.repo.create(**tenant_data)
        if admin_user_ids:
            memberships = (await self.session.execute(select(UserTenants).where(
                UserTenants.tenant_id == tenant.id, UserTenants.user_id.in_(admin_user_ids),
            ))).scalars().all()
            for membership in memberships:
                membership.is_tenant_admin = True
            if len(memberships) != len(set(admin_user_ids)):
                raise ValueError("tenant_admins_must_belong_to_tenant")
        self._enqueue_tenant_reconcile(str(tenant.id))
        return await self._build_tenant_response(tenant)
    
    async def update_tenant(self, tenant_id: str, update_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Update tenant"""
        existing = await self.repo.get_by_id(uuid.UUID(tenant_id))
        if not existing:
            return None
        if getattr(existing, "lifecycle_status", "active") != "active":
            raise ValueError("deprecated")
        if update_data.get("name") and update_data["name"] != existing.name:
            duplicate = await self.repo.get_by_name(update_data["name"])
            if duplicate:
                raise ValueError("tenant_name_already_exists")
        prev_alias = getattr(existing, "embedding_model_alias", None) if existing else None
        if "memory_scope_keys" in update_data:
            update_data["memory_scope_keys"] = await MemoryScopePreferencesService(self.session).validate_keys(update_data["memory_scope_keys"])
        admin_user_ids = update_data.pop("tenant_admin_user_ids", None)
        default_flag = update_data.pop("is_default", None)

        # Map extra_embed_model to embedding_model_alias for backward compatibility
        if "extra_embed_model" in update_data:
            update_data["embedding_model_alias"] = update_data.pop("extra_embed_model") or None
            
        # Validate models if provided
        if "embedding_model_alias" in update_data:
            await self.validate_tenant_models(update_data.get("embedding_model_alias"))
        
        if "embedding_model_alias" in update_data:
            from app.services.rag_encoder_cutover import (
                get_default_encoder, lock_encoder_changes, require_document_index_coverage,
            )

            await lock_encoder_changes(self.session)
            await self.session.refresh(existing, ["embedding_model_alias"])
            prev_alias = existing.embedding_model_alias
            alias = update_data["embedding_model_alias"]
            if prev_alias and alias != prev_alias:
                candidate = await self.model_repo.get_by_alias(alias) if alias else await get_default_encoder(self.session)
                await require_document_index_coverage(self.session, candidate, tenant_id=uuid.UUID(tenant_id))

        tenant_uuid = uuid.UUID(tenant_id)
        if admin_user_ids is not None:
            memberships = (await self.session.execute(select(UserTenants).where(UserTenants.tenant_id == tenant_uuid))).scalars().all()
            requested = set(admin_user_ids)
            by_user = {membership.user_id: membership for membership in memberships}
            if not requested.issubset(by_user):
                raise ValueError("tenant_admins_must_belong_to_tenant")
            for user_id, membership in by_user.items():
                membership.is_tenant_admin = user_id in requested
        tenant = await self.repo.update(tenant_uuid, **update_data)
        if not tenant:
            return None

        if default_flag is True:
            updated_default = await self.repo.set_platform_default(tenant_uuid)
            if updated_default:
                tenant = updated_default
        elif default_flag is False and bool(getattr(existing, "is_platform_default", False)):
            raise ValueError("cannot_unset_default_tenant_directly")

        new_alias = getattr(tenant, "embedding_model_alias", None)
        if prev_alias != new_alias:
            self._enqueue_tenant_reconcile(str(tenant.id))

        return await self._build_tenant_response(tenant)
    
    async def validate_tenant_models(self, embedding_model_alias: Optional[str]) -> None:
        """Validate tenant's extra embedding model"""
        if not embedding_model_alias:
            return
        model = await self.model_repo.get_by_alias(embedding_model_alias)
        if not model:
            raise ValueError(f"Embedding model '{embedding_model_alias}' not found")
        if model.type != ModelType.EMBEDDING:
            raise ValueError(f"Model '{embedding_model_alias}' is not an embedding model")
        if model.status != ModelStatus.AVAILABLE:
            raise ValueError(f"Model '{embedding_model_alias}' is not available (status: {model.status})")
        if model.default_for_type:
            raise ValueError("Default embedding model is already in use and cannot be selected as extra")
    
    async def get_tenant_active_models(self, tenant_id: str) -> Dict[str, Any]:
        """Get resolved active models for a tenant: global embedding + optional extra, and global reranker"""
        tenant = await self.repo.get_by_id(uuid.UUID(tenant_id))
        if not tenant:
            raise ValueError("Tenant not found")
        
        response = await self._build_tenant_response(tenant)
        return {
            "embed_models": response["embed_models_info"],
            "rerank_model": response["rerank_model_info"],
        }

    async def _build_tenant_response(
        self,
        tenant,
        global_embed=None,
        global_rerank=None,
    ) -> Dict[str, Any]:
        if global_embed is None:
            global_embed = await self.model_repo.get_global_by_type(ModelType.EMBEDDING)
        if global_rerank is None:
            global_rerank = await self.model_repo.get_global_by_type(ModelType.RERANKER)

        embed_models: List[str] = []
        embed_models_info: List[Dict[str, Any]] = []

        if global_embed and global_embed.status == ModelStatus.AVAILABLE:
            embed_models.append(global_embed.alias)
            vector_dim = global_embed.extra_config.get('vector_dim') if global_embed.extra_config else None
            embed_models_info.append(
                {
                    "model": global_embed.alias,
                    "version": global_embed.model_version,
                    "vector_dim": vector_dim,
                    "global": True,
                }
            )

        if tenant.embedding_model_alias:
            extra_model = await self.model_repo.get_by_alias(tenant.embedding_model_alias)
            if (
                extra_model
                and extra_model.status == ModelStatus.AVAILABLE
                and extra_model.alias not in embed_models
            ):
                embed_models.append(extra_model.alias)
                vector_dim = extra_model.extra_config.get('vector_dim') if extra_model.extra_config else None
                embed_models_info.append(
                    {
                        "model": extra_model.alias,
                        "version": extra_model.model_version,
                        "vector_dim": vector_dim,
                        "global": False,
                    }
                )

        rerank_model = None
        rerank_model_info = None
        if global_rerank and global_rerank.status == ModelStatus.AVAILABLE:
            rerank_model = global_rerank.alias
            rerank_model_info = {
                "model": global_rerank.alias,
                "version": global_rerank.model_version,
                "global": True,
            }

        admin_result = await self.session.execute(
            select(UserTenants.user_id).where(
                UserTenants.tenant_id == tenant.id, UserTenants.is_tenant_admin.is_(True),
            )
        )
        admin_scalars = admin_result.scalars()
        if inspect.isawaitable(admin_scalars):
            admin_scalars = await admin_scalars
        tenant_admin_user_ids = admin_scalars.all()
        if inspect.isawaitable(tenant_admin_user_ids):
            tenant_admin_user_ids = await tenant_admin_user_ids

        return {
            "id": str(tenant.id),
            "tenant_admin_user_ids": [str(user_id) for user_id in tenant_admin_user_ids],
            "memory_scope_keys": list(getattr(tenant, "memory_scope_keys", None) or []),
            "name": tenant.name,
            "description": tenant.description,
            "is_active": tenant.is_active,
            "is_default": bool(getattr(tenant, "is_platform_default", False)),
            "lifecycle_status": getattr(tenant, "lifecycle_status", "active"),
            "deprecated_at": getattr(tenant, "deprecated_at", None),
            "retention_days": getattr(tenant, "retention_days", 14),
            "embed_models": embed_models,
            "embed_models_info": embed_models_info,
            "rerank_model": rerank_model,
            "rerank_model_info": rerank_model_info,
            "extra_embed_model": tenant.embedding_model_alias,
            "created_at": tenant.created_at,
            "updated_at": tenant.updated_at,
        }
