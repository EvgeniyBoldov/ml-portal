"""
Application startup tasks.

All one-time initialization that runs during lifespan (after DB is ready):
  1. ensure_default_admin   — create default admin user + tenant if absent
  2. register_embedding_models — load enabled models into EmbeddingServiceFactory
  3. sync_tool_catalog       — sync ToolRegistry → tools table
  4. sync_tool_backend_releases — sync versioned registry → backend_releases table
  5. rescan_local_instances  — reconcile local ToolInstances (RAG, collections)
  6. validate_connectors     — validate connector subtype/config contracts (fail-fast)

Each task is isolated: failure is logged but does NOT abort startup.
"""
from __future__ import annotations

import asyncio
import os
from typing import Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger

logger = get_logger(__name__)


async def ensure_default_admin(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Create default admin user and default tenant if they do not exist."""
    try:
        from app.models.user import Users
        from app.models.tenant import Tenants, UserTenants
        from app.core.security import hash_password
        from sqlalchemy import select
        import uuid as _uuid

        admin_login = os.getenv("DEFAULT_ADMIN_LOGIN", "admin")
        admin_password = os.getenv("DEFAULT_ADMIN_PASSWORD", "admin123")
        admin_email = os.getenv("DEFAULT_ADMIN_EMAIL", "admin@example.com")

        async with session_factory() as session:
            tenant_result = await session.execute(
                select(Tenants).where(Tenants.name == "default")
            )
            default_tenant = tenant_result.scalar_one_or_none()

            if not default_tenant:
                platform_default_id = await session.scalar(
                    select(Tenants.id).where(Tenants.is_platform_default.is_(True))
                )
                default_tenant = Tenants(
                    id=_uuid.uuid4(),
                    name="default",
                    description="Default tenant",
                    is_active=True,
                    is_platform_default=platform_default_id is None,
                )
                session.add(default_tenant)
                await session.flush()
                logger.info("Created default tenant")

            result = await session.execute(
                select(Users).where(Users.login == admin_login)
            )
            admin = result.scalar_one_or_none()

            if not admin:
                admin = Users(
                    id=_uuid.uuid4(),
                    login=admin_login,
                    email=admin_email,
                    password_hash=hash_password(admin_password),
                    role="admin",
                    is_admin=True,
                    is_active=True,
                )
                session.add(admin)
                await session.flush()
                logger.info(f"Created default admin user: {admin_login}")
            else:
                updated = False
                if not admin.is_admin or admin.role != "admin":
                    admin.role = "admin"
                    admin.is_admin = True
                    updated = True
                if not admin.is_active:
                    admin.is_active = True
                    updated = True
                if updated:
                    await session.flush()
                    logger.info(f"Normalized role for default admin user: {admin_login}")

            link_result = await session.execute(
                select(UserTenants).where(
                    UserTenants.user_id == admin.id,
                    UserTenants.tenant_id == default_tenant.id,
                )
            )
            if not link_result.scalar_one_or_none():
                session.add(
                    UserTenants(
                        id=_uuid.uuid4(),
                        user_id=admin.id,
                        tenant_id=default_tenant.id,
                        is_default=True,
                    )
                )
                logger.info("Linked admin user to default tenant")

            await session.commit()
            logger.info(f"Admin user '{admin_login}' ready with tenant '{default_tenant.name}'")
    except Exception as exc:
        logger.error(f"Failed to create default admin: {exc}")


async def register_embedding_models(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Load enabled embedding models from DB into EmbeddingServiceFactory."""
    try:
        from app.models.model_registry import Model, ModelType
        from sqlalchemy import select

        async with session_factory() as session:
            result = await session.execute(
                select(Model).where(
                    (Model.type == ModelType.EMBEDDING) & (Model.enabled == True)
                )
            )
            models = result.scalars().all()

            for model in models:
                from app.services.embedding_model_config_service import EmbeddingModelConfigService
                await EmbeddingModelConfigService.ensure_registered(session, model.alias)
                logger.info(f"Registered embedding model: {model.alias}")

            logger.info(f"Registered {len(models)} embedding models")
    except Exception as exc:
        logger.error(f"Failed to register embedding models: {exc}")


async def sync_tool_catalog(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Sync runtime ToolRegistry entries into the tools table."""
    try:
        from app.agents.registry import ToolRegistry
        from app.services.tool_catalog_sync_service import ToolCatalogSyncService

        ToolRegistry._ensure_initialized()

        async with session_factory() as session:
            stats = await ToolCatalogSyncService(session).sync_tools()
            await session.commit()
            logger.info(f"Tool catalog sync: {stats}")
    except Exception as exc:
        logger.error(f"Failed to sync tool catalog: {exc}")


async def sync_tool_backend_releases(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Sync versioned registry tools into backend_releases table."""
    try:
        from app.services.tool_backend_release_sync_service import ToolBackendReleaseSyncService

        async with session_factory() as session:
            service = ToolBackendReleaseSyncService(
                session,
                worker_build_id=os.getenv("WORKER_BUILD_ID"),
            )
            stats = await service.sync_backend_releases()
            await session.commit()
            logger.info(f"Tool backend release sync: {stats}")
    except Exception as exc:
        logger.error(f"Failed to sync tool backend releases: {exc}")


async def rescan_local_instances(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Reconcile local ToolInstances (RAG global, collection instances)."""
    try:
        from app.services.tool_instance_service import ToolInstanceService

        async with session_factory() as session:
            result = await ToolInstanceService(session).rescan_local_instances()
            await session.commit()
            logger.info(
                f"Local instance rescan: created={result.created}, "
                f"deleted={result.deleted}, errors={result.errors}"
            )
    except Exception as exc:
        logger.error(f"Failed to rescan local instances: {exc}")


async def sync_discovered_tools(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """
    Refresh discovered_tools snapshots for local + MCP providers.

    Prevents runtime NO_OPERATIONS drift when local capabilities are not yet
    present/active in discovered_tools after restart.
    """
    try:
        from app.services.tool_discovery_service import ToolDiscoveryService

        async with session_factory() as session:
            stats = await ToolDiscoveryService(session).rescan_all()
            await session.commit()
            logger.info(
                "Discovery rescan: local_upserted=%s mcp_upserted=%s marked_inactive=%s",
                stats.get("local_upserted"),
                stats.get("mcp_upserted"),
                stats.get("marked_inactive"),
            )
    except Exception as exc:
        logger.error(f"Failed to sync discovered tools: {exc}")


async def validate_connectors(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """
    Validate all connectors against subtype templates.
    This task is fail-fast by design and must break startup on mismatch.
    """
    from sqlalchemy import select

    from app.models.tool_instance import ToolInstance
    from app.services.connector_templates import (
        normalize_data_connector_subtype,
        validate_connector_config,
    )

    async with session_factory() as session:
        result = await session.execute(select(ToolInstance).order_by(ToolInstance.slug))
        instances = list(result.scalars().all())

        errors: list[str] = []
        for inst in instances:
            connector_type = str(inst.connector_type or "").strip().lower()
            subtype = str(inst.connector_subtype or "").strip().lower() or None
            if connector_type != "data" and subtype is not None:
                errors.append(
                    f"{inst.slug}: connector_subtype is allowed only for data connectors "
                    f"(got type={connector_type}, subtype={subtype})"
                )
                continue
            try:
                normalized_subtype = normalize_data_connector_subtype(
                    connector_type=connector_type,
                    connector_subtype=subtype,
                    legacy_domain=inst.domain,
                )
                validate_connector_config(
                    connector_type=connector_type,
                    connector_subtype=normalized_subtype,
                    config=inst.config,
                )
            except Exception as exc:
                errors.append(f"{inst.slug}: {exc}")

        if errors:
            raise RuntimeError(
                "Connector template validation failed:\n" + "\n".join(errors)
            )


async def validate_role_contracts_task(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Validate system LLM role contracts against Pydantic models.

    This is fail-fast: schema divergence blocks startup.
    """
    from app.services.system_llm_role_contracts import validate_role_contracts

    errors = validate_role_contracts()
    if errors:
        error_lines = [f"  {role.value}: {msg}" for role, msg in errors.items()]
        raise RuntimeError(
            "Role contract validation failed:\n" + "\n".join(error_lines)
        )
    logger.info("Role contracts validated successfully")


async def ensure_runtime_role_defaults(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Create registered role defaults idempotently at startup."""
    from app.services.system_llm_role_service import SystemLLMRoleService

    async with session_factory() as session:
        await SystemLLMRoleService(session).ensure_default_roles()
        await session.commit()


async def sync_periodic_tasks(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Sync celery beat schedule into periodic_tasks registry."""
    from app.services.periodic_task_sync_service import PeriodicTaskSyncService

    async with session_factory() as session:
        await PeriodicTaskSyncService(session).sync_from_beat()
        await session.commit()
    logger.info("Periodic tasks synced from beat schedule")


def _ensure_s3_buckets_sync(bucket_names: list[str]) -> list[str]:
    """Blocking bucket provisioning, run off the event loop by its caller."""
    from app.adapters.s3_client import s3_manager

    client = s3_manager._get_client()
    created: list[str] = []
    for name in bucket_names:
        try:
            client.head_bucket(Bucket=name)
        except Exception:
            try:
                client.create_bucket(Bucket=name)
                created.append(name)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[startup] Failed to create S3 bucket {name}: {exc}")
    return created


async def ensure_s3_buckets(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Create configured S3/MinIO buckets if they do not exist.

    The chat turn pipeline saves its run context to ``S3_BUCKET_CHAT_UPLOADS``
    without lazily creating the bucket (unlike the attachment/RAG upload
    services). On a fresh MinIO volume the bucket is absent, so the first chat
    turn fails with ``NoSuchBucket``. Creating the buckets at startup makes the
    storage layout self-healing regardless of which flow runs first.
    """
    try:
        from app.core.config import get_settings

        settings = get_settings()
        bucket_names = [
            settings.S3_BUCKET_CHAT_UPLOADS,
            settings.S3_BUCKET_RAG,
            settings.S3_BUCKET_ARTIFACTS,
        ]
        # Deduplicate while preserving order; skip empty values.
        unique_names = list(dict.fromkeys(name for name in bucket_names if name))
        if not unique_names:
            return

        # boto3 is synchronous: keep it off the event loop, especially because
        # an unavailable MinIO otherwise blocks startup for the connect timeout.
        created = await asyncio.to_thread(_ensure_s3_buckets_sync, unique_names)
        if created:
            logger.info(f"[startup] Created S3 buckets: {', '.join(created)}")
    except Exception as exc:  # noqa: BLE001
        # Isolated task: never abort startup over storage provisioning.
        logger.warning(f"[startup] ensure_s3_buckets failed: {exc}")


async def run_all(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Run all startup tasks in order. Each failure is isolated."""
    tasks: list[tuple[str, Callable]] = [
        ("validate_role_contracts", validate_role_contracts_task),
        ("ensure_runtime_role_defaults", ensure_runtime_role_defaults),
        ("ensure_default_admin", ensure_default_admin),
        ("register_embedding_models", register_embedding_models),
        ("sync_tool_catalog", sync_tool_catalog),
        ("sync_tool_backend_releases", sync_tool_backend_releases),
        ("rescan_local_instances", rescan_local_instances),
        ("sync_discovered_tools", sync_discovered_tools),
        ("validate_connectors", validate_connectors),
        ("sync_periodic_tasks", sync_periodic_tasks),
        ("ensure_s3_buckets", ensure_s3_buckets),
    ]
    for name, task in tasks:
        logger.info(f"[startup] Running {name}...")
        await task(session_factory)
