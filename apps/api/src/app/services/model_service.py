"""Model Service

New architecture: models are added manually via API, not scanned from filesystem.
Service handles CRUD operations and health checks for LLM and Embedding models.
"""
from __future__ import annotations
from typing import List, Optional, Dict, Any
import uuid
from datetime import datetime, timezone
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update as sa_update, event
from sqlalchemy.orm import Session
from app.models.model_registry import Model, ModelType, ModelStatus, HealthStatus
from app.core.exceptions import ConflictError
from app.core.logging import get_logger
from app.services.rag_encoder_cutover import (
    changes_encoder_identity,
    get_default_encoder,
    lock_encoder_changes,
    protect_indexed_encoder,
    require_document_index_coverage,
)

logger = get_logger(__name__)


@event.listens_for(Session, "after_commit")
def _dispatch_long_memory_reindex(session: Session) -> None:
    if session.in_nested_transaction() or not session.info.pop("long_memory_reindex", False):
        return
    try:
        from app.workers.tasks_hipporag_document import reconcile_long_memory_reindex
        reconcile_long_memory_reindex.delay()
    except Exception:
        # The durable request is committed; Beat retries dispatch after outages.
        logger.exception("Failed to dispatch LongMemory reindex; request remains queued")


@event.listens_for(Session, "after_rollback")
def _discard_long_memory_dispatch(session: Session) -> None:
    if not session.in_nested_transaction():
        session.info.pop("long_memory_reindex", None)


class ModelService:
    """Service for model CRUD operations and health checks"""
    
    def __init__(self, session: AsyncSession):
        self.session = session

    @staticmethod
    def _enqueue_embedding_status_reconcile(
        model_alias: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> None:
        try:
            from app.workers.tasks_rag_model_reconcile import (
                reconcile_rag_statuses_for_embedding_model,
            )

            reconcile_rag_statuses_for_embedding_model.delay(model_alias, tenant_id)
        except Exception as exc:
            logger.warning(
                "failed_to_enqueue_embedding_status_reconcile",
                extra={"model_alias": model_alias, "tenant_id": tenant_id, "error": str(exc)},
            )
    
    def _normalize_payload(self, data: Dict[str, Any]) -> Dict[str, Any]:
        from app.services.model_capabilities import normalize_capability_payload
        payload = normalize_capability_payload(data)

        connector = payload.get("connector")
        if connector is None:
            provider = (payload.get("provider") or "").lower()
            model_type = payload.get("type")
            model_type_value = model_type.value if hasattr(model_type, "value") else model_type
            if provider == "local" and model_type_value == "embedding":
                connector = "local_emb_http"
            elif provider == "local" and model_type_value == "reranker":
                connector = "local_rerank_http"
            elif provider == "local" and model_type_value == "llm_chat":
                connector = "local_llm_http"
            elif provider == "litellm":
                connector = "litellm_http"
            elif provider == "azure":
                connector = "azure_openai_http"
            else:
                connector = "openai_http"
            payload["connector"] = connector

        if payload.get("instance_id") == "":
            payload["instance_id"] = None
        if payload.get("base_url") == "":
            payload["base_url"] = None

        if str(connector).startswith("local_"):
            if not payload.get("base_url") and payload.get("extra_config") and payload["extra_config"].get("base_url"):
                payload["base_url"] = payload["extra_config"]["base_url"]
            if not payload.get("base_url") and not payload.get("instance_id"):
                raise ValueError("Local connector requires instance_id or base_url")
        payload.setdefault("provider", "")
        return payload
    
    async def create_model(self, data: Dict[str, Any]) -> Model:
        """Create a new model
        
        Args:
            data: Model data (alias, name, type, provider, etc.)
            
        Returns:
            Created model
        """
        data = self._normalize_payload(data)
        long_memory_changed = bool(data.get("use_for_long_memory"))
        if long_memory_changed:
            self._validate_long_memory_encoder(data)
            from app.repositories.long_memory_config_repository import LongMemoryConfigRepository
            await LongMemoryConfigRepository(self.session).select_encoder()
        
        # Check if alias already exists
        existing = await self.get_by_alias(data.get("alias"))
        if existing:
            raise ValueError(f"Model with alias '{data['alias']}' already exists")
        
        # If default_for_type=True, unset previous default
        if data.get("default_for_type"):
            model_type = data["type"]
            if isinstance(model_type, str):
                model_type = ModelType(model_type)
            if model_type == ModelType.EMBEDDING:
                await lock_encoder_changes(self.session)
                if await get_default_encoder(self.session) is not None:
                    await require_document_index_coverage(self.session, None)
            await self._unset_default_for_type(model_type)
        
        # Convert instance_id string to UUID if present
        if data.get("instance_id") and isinstance(data["instance_id"], str):
            data["instance_id"] = uuid.UUID(data["instance_id"])
        
        # Convert string enum fields to enum objects
        if isinstance(data.get("type"), str):
            data["type"] = ModelType(data["type"])
        if isinstance(data.get("status"), str):
            data["status"] = ModelStatus(data["status"])
        
        model = Model(**data)
        self.session.add(model)
        await self.session.flush()
        if long_memory_changed:
            await LongMemoryConfigRepository(self.session).request_reindex(model.id)
            self.session.info["long_memory_reindex"] = True

        logger.info(f"Created model: {model.alias} (type={model.type}, provider={model.provider})")
        if model.type == ModelType.EMBEDDING:
            # New embedding model can impact status semantics globally.
            self._enqueue_embedding_status_reconcile()
        return model
    
    async def get_by_id(self, model_id: uuid.UUID) -> Optional[Model]:
        """Get model by ID"""
        result = await self.session.execute(
            select(Model).where(
                Model.id == model_id,
                Model.deleted_at.is_(None)
            )
        )
        return result.scalar_one_or_none()
    
    async def get_by_alias(self, alias: str) -> Optional[Model]:
        """Get model by alias"""
        result = await self.session.execute(
            select(Model).where(
                Model.alias == alias,
                Model.deleted_at.is_(None)
            )
        )
        return result.scalar_one_or_none()
    
    async def list_models(
        self,
        type: Optional[ModelType] = None,
        status: Optional[ModelStatus] = None,
        enabled_only: bool = False,
        search: Optional[str] = None
    ) -> List[Model]:
        """List models with filters"""
        query = select(Model).where(Model.deleted_at.is_(None))
        
        if type:
            query = query.where(Model.type == type)
        if status:
            query = query.where(Model.status == status)
        if enabled_only:
            query = query.where(Model.enabled == True)
        if search:
            query = query.where(
                (Model.alias.ilike(f"%{search}%")) |
                (Model.name.ilike(f"%{search}%")) |
                (Model.provider_model_name.ilike(f"%{search}%"))
            )
        
        query = query.order_by(Model.type, Model.alias)
        
        result = await self.session.execute(query)
        return list(result.scalars().all())
    
    async def update_model(
        self,
        model_id: uuid.UUID,
        data: Dict[str, Any]
    ) -> Optional[Model]:
        """Update model
        
        Args:
            model_id: Model ID
            data: Fields to update
            
        Returns:
            Updated model or None if not found
        """
        model = await self.get_by_id(model_id)
        if not model:
            return None
        if model.type == ModelType.EMBEDDING and (
            "default_for_type" in data or changes_encoder_identity(model, data)
        ):
            await lock_encoder_changes(self.session)
            await self.session.refresh(model)
        if "capabilities_checked_at" not in data and any(
            key in data and data[key] != getattr(model, key, None)
            for key in ("embedding_dimensions", "max_input_tokens", "vector_normalized", "model_version")
        ):
            data = {**data, "capabilities_checked_at": None}
        identity_changed = model.type == ModelType.EMBEDDING and changes_encoder_identity(model, data)
        old_default_for_type = bool(model.default_for_type)
        old_long_memory = bool(model.use_for_long_memory)
        # Verification/health snapshots are diagnostic, not encoder changes.
        encoder_config_changed = old_long_memory and any(
            key in data and data[key] != getattr(model, key, None)
            for key in ("provider_model_name", "base_url", "instance_id", "connector", "model_version", "embedding_dimensions", "max_input_tokens", "vector_normalized")
        )
        if old_long_memory and "extra_config" in data:
            encoder_config_changed |= (data.get("extra_config") or {}).get("revision") != (model.extra_config or {}).get("revision")

        data = self._normalize_payload({
            "type": model.type,
            "provider": data.get("provider", model.provider),
            "connector": data.get("connector", model.connector),
            "instance_id": data.get("instance_id", model.instance_id),
            "base_url": data.get("base_url", model.base_url),
            "extra_config": data.get("extra_config", model.extra_config),
            "embedding_dimensions": getattr(model, "embedding_dimensions", None),
            "max_input_tokens": getattr(model, "max_input_tokens", None),
            "vector_normalized": getattr(model, "vector_normalized", None),
            **data,
        })
        if model.type == ModelType.EMBEDDING:
            if identity_changed:
                await protect_indexed_encoder(self.session, model.alias)
            if data.get("default_for_type") and not old_default_for_type:
                if not data.get("enabled", model.enabled) or data.get("status", model.status) != ModelStatus.AVAILABLE:
                    raise ConflictError("The default embedding model must be available")
                previous = await get_default_encoder(self.session)
                if previous is not None and previous.id != model.id:
                    await require_document_index_coverage(self.session, model)
            elif data.get("default_for_type") is False and old_default_for_type:
                replacement = await get_default_encoder(self.session, exclude_id=model.id)
                if replacement is not None and (
                    replacement.default_for_type
                    or (replacement.created_at, replacement.id) < (model.created_at, model.id)
                ):
                    await require_document_index_coverage(self.session, replacement)

        if old_long_memory and data.get("use_for_long_memory") is False:
            raise ValueError("Select another embedding model for LongMemory before removing the current encoder")
        if old_long_memory or data.get("use_for_long_memory"):
            self._validate_long_memory_encoder({"enabled": model.enabled, "status": model.status, **data})
        long_memory_changed = bool(data.get("use_for_long_memory")) and not old_long_memory
        if long_memory_changed:
            from app.repositories.long_memory_config_repository import LongMemoryConfigRepository
            await LongMemoryConfigRepository(self.session).select_encoder()
        
        # If setting default_for_type=True, unset previous default
        if data.get("default_for_type") and not model.default_for_type:
            await self._unset_default_for_type(model.type)
        
        # Convert instance_id string to UUID if present
        if data.get("instance_id") and isinstance(data["instance_id"], str):
            data["instance_id"] = uuid.UUID(data["instance_id"])

        # Normalize enum-like fields when update payload comes from API as plain strings
        if isinstance(data.get("type"), str):
            data["type"] = ModelType(data["type"])
        if isinstance(data.get("status"), str):
            data["status"] = ModelStatus(data["status"])
        if isinstance(data.get("health_status"), str):
            data["health_status"] = HealthStatus(data["health_status"])

        # Update fields
        for key, value in data.items():
            if hasattr(model, key):
                setattr(model, key, value)
        
        model.updated_at = datetime.now(timezone.utc)
        await self.session.flush()
        if long_memory_changed or encoder_config_changed:
            from app.repositories.long_memory_config_repository import LongMemoryConfigRepository
            await LongMemoryConfigRepository(self.session).request_reindex(model.id)
            self.session.info["long_memory_reindex"] = True
        
        # Invalidate ModelResolver cache for this alias
        from app.services.model_resolver import ModelResolver
        ModelResolver.invalidate_cache(model.alias)
        
        logger.info(f"Updated model: {model.alias}")
        if model.type == ModelType.EMBEDDING:
            # Default/availability changes affect effective status across documents.
            if old_default_for_type != bool(model.default_for_type):
                self._enqueue_embedding_status_reconcile()
            else:
                self._enqueue_embedding_status_reconcile(model.alias)
        return model
    
    async def delete_model(self, model_id: uuid.UUID) -> bool:
        """Soft delete model
        
        Args:
            model_id: Model ID
            
        Returns:
            True if deleted, False if not found
        Raises:
            ValueError: If trying to delete a system model
        """
        model = await self.get_by_id(model_id)
        if not model:
            return False
        
        if model.is_system:
            raise ValueError(f"Cannot delete system model: {model.alias}")
        if model.use_for_long_memory:
            raise ValueError("Select another LongMemory encoder before deleting this model")
        
        model.deleted_at = datetime.now(timezone.utc)
        model.enabled = False
        await self.session.flush()

        logger.info(f"Deleted model: {model.alias}")
        if model.type == ModelType.EMBEDDING:
            self._enqueue_embedding_status_reconcile()
        return True
    
    
    async def update_health_status(
        self,
        model_id: uuid.UUID,
        status: HealthStatus,
        latency_ms: Optional[int] = None,
        error: Optional[str] = None
    ) -> bool:
        """Update model health status
        
        Args:
            model_id: Model ID
            status: Health status
            latency_ms: Response latency in milliseconds
            error: Error message if unhealthy
            
        Returns:
            True if updated, False if not found
        """
        model = await self.get_by_id(model_id)
        if not model:
            return False
        
        old_health = model.health_status
        old_status = model.status
        model.health_status = status
        model.health_latency_ms = latency_ms
        model.health_error = error
        model.last_health_check_at = datetime.now(timezone.utc)
        
        # Auto-disable if unhealthy
        if status == HealthStatus.UNAVAILABLE:
            model.status = ModelStatus.UNAVAILABLE
        elif status == HealthStatus.HEALTHY and model.status == ModelStatus.UNAVAILABLE:
            model.status = ModelStatus.AVAILABLE
        
        await self.session.flush()
        
        logger.info(f"Health check for {model.alias}: {status} ({latency_ms}ms)")
        if (
            model.type == ModelType.EMBEDDING
            and (old_health != model.health_status or old_status != model.status)
        ):
            self._enqueue_embedding_status_reconcile(model.alias)
        return True
    
    async def _unset_default_for_type(self, type: ModelType):
        """Unset default_for_type for all models of given type"""
        await self.session.execute(
            sa_update(Model)
            .where(Model.type == type, Model.default_for_type == True)
            .values(default_for_type=False)
        )
        await self.session.flush()

    @staticmethod
    def _validate_long_memory_encoder(data: Dict[str, Any]) -> None:
        if data.get("type") not in (ModelType.EMBEDDING, "embedding"):
            raise ValueError("Only embedding models can be used for LongMemory")
        if not data.get("enabled", True) or data.get("status", ModelStatus.AVAILABLE) not in (ModelStatus.AVAILABLE, "available"):
            raise ValueError("The LongMemory encoder must be enabled and available")
