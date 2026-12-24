"""
ToolDiscoveryService — сканирование и кеширование инструментов.

Два источника:
- LOCAL: из ToolRegistry (builtins), привязанные к конкретному local service instance.
- MCP: из service.remote.mcp ToolInstance. Типы данных определяются по связям коннекторов.

Результаты сохраняются в discovered_tools.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple
from uuid import UUID

from sqlalchemy import delete, func, or_, select, text as sa_text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import selectinload

from app.agents.mcp_discovery import parse_discovered_operation
from app.agents.registry import ToolRegistry
from app.core.logging import get_logger
from app.models.discovered_tool import DiscoveredTool
from app.models.tool_instance import ToolInstance
from app.repositories.tool_instance_repository import ToolInstanceRepository
from app.services.instance_capabilities import is_mcp_service_instance
from app.services.mcp_direct_auth import is_direct_mcp_provider, transport_auth_headers
from app.services.mcp_jsonrpc_client import mcp_list_tools


class LocalProviderKind:
    """Known provider_kind values for local (platform-managed) MCP instances."""
    DOCUMENTS = "local_documents"
    TABLES = "local_tables"
    TEMPLATES = "local_templates"

    _DOMAIN_MAP: Dict[str, str] = {
        DOCUMENTS: "collection.document",
        TABLES: "collection.table",
        TEMPLATES: "collection.template",
    }

    @classmethod
    def to_domain(cls, kind: str) -> Optional[str]:
        return cls._DOMAIN_MAP.get(kind)

    @classmethod
    def known_kinds(cls) -> frozenset[str]:
        return frozenset(cls._DOMAIN_MAP)

logger = get_logger(__name__)


def _normalize_policy_risk(value: Optional[str]) -> Optional[str]:
    """Normalize a trusted initial classification into the platform binary enum.

    MCP discovery only supplies safe/risky after the adapter policy boundary.
    Legacy labels are mapped only for first-party local handlers.
    """
    normalized = str(value or "").strip().lower().replace("-", "_")
    if normalized in {"safe", "read_only", "readonly"}:
        return "safe"
    if normalized in {"risky", "write", "mutable", "mutating", "destructive", "dangerous"}:
        return "risky"
    return None

# PostgreSQL advisory lock expects signed int64.
# Keep a stable 8-byte key within bigint range.
_RESCAN_ADVISORY_LOCK_KEY: int = 0x746F6F6C7363616E  # "toolscan"


class ToolDiscoveryService:
    """Scan local registry + MCP providers → upsert into discovered_tools."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self._last_mcp_scan_failures: List[Dict[str, str]] = []

    async def rescan_all(self) -> Dict[str, Any]:
        """
        Full rescan: local tools + all active MCP providers.
        Returns stats dict.
        """
        return await self.rescan(include_local=True, provider_instance_id=None)

    async def rescan(
        self,
        *,
        include_local: bool,
        provider_instance_id: Optional[UUID],
    ) -> Dict[str, Any]:
        """
        Scoped rescan:
        - include_local=True -> local registry scan
        - provider_instance_id=<uuid> -> scan only one MCP provider
        - provider_instance_id=None -> scan all active MCP providers

        Uses pg_try_advisory_lock to prevent concurrent rescans from racing
        against each other and against runtime tool resolution.
        """
        lock_result = await self.session.execute(
            sa_text("SELECT pg_try_advisory_xact_lock(:key)"),
            {"key": _RESCAN_ADVISORY_LOCK_KEY},
        )
        lock_acquired = bool(lock_result.scalar())
        if not lock_acquired:
            logger.info("tool_discovery_rescan_skipped_lock_held")
            return {
                "scope": "provider" if provider_instance_id else "all",
                "provider_instance_id": str(provider_instance_id) if provider_instance_id else None,
                "skipped": True,
                "reason": "concurrent_rescan_in_progress",
            }

        now = datetime.now(timezone.utc)
        local_count = 0
        system_count = 0
        if include_local:
            local_count = await self._scan_local_tools(now)
            system_count = await self._scan_system_tools(now)

        mcp_count, scanned_provider_ids = await self._scan_mcp_providers(
            now,
            provider_instance_id=provider_instance_id,
        )

        stale = await self._mark_stale(
            now,
            include_local=include_local,
            full_mcp_scan=provider_instance_id is None,
            scanned_provider_ids=scanned_provider_ids,
            failed_provider_ids=[UUID(failure["provider_instance_id"]) for failure in self._last_mcp_scan_failures],
        )
        deleted_inactive = await self._delete_inactive_tools()

        await self.session.flush()
        return {
            "scope": "provider" if provider_instance_id else "all",
            "provider_instance_id": str(provider_instance_id) if provider_instance_id else None,
            "local_upserted": local_count,
            "system_upserted": system_count,
            "mcp_upserted": mcp_count,
            "mcp_scanned_providers": [str(pid) for pid in scanned_provider_ids],
            "mcp_failed_providers": list(self._last_mcp_scan_failures),
            "marked_inactive": stale,
            "deleted_inactive": deleted_inactive,
        }

    async def list_all(
        self,
        *,
        source: Optional[str] = None,
        provider_instance_id: Optional[UUID] = None,
        domain: Optional[str] = None,
        is_active: Optional[bool] = None,
    ) -> List[DiscoveredTool]:
        """List discovered tools with optional filters."""
        stmt = (
            select(DiscoveredTool)
            .options(
                selectinload(DiscoveredTool.tool),
                selectinload(DiscoveredTool.provider_instance),
            )
            .order_by(DiscoveredTool.slug)
        )
        if source:
            stmt = stmt.where(DiscoveredTool.source == source)
        if provider_instance_id is not None:
            stmt = stmt.where(DiscoveredTool.provider_instance_id == provider_instance_id)
        if domain:
            stmt = stmt.where(DiscoveredTool.domains.any(domain))
        if is_active is not None:
            stmt = stmt.where(DiscoveredTool.is_active == is_active)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def source_types_for(self, tools: Sequence[DiscoveredTool]) -> Dict[UUID, List[str]]:
        """Describe configured source types without resolving runtime availability."""
        mcp_provider_ids = {
            tool.provider_instance_id
            for tool in tools
            if tool.source == "mcp" and tool.provider_instance_id is not None
        }
        types_by_provider: dict[UUID, set[str]] = defaultdict(set)
        if mcp_provider_ids:
            links = await ToolInstanceRepository(self.session).list_linked_data_types(mcp_provider_ids)
            for provider_id, source_type in links:
                types_by_provider[provider_id].add(source_type)

        source_types: dict[UUID, list[str]] = {}
        for tool in tools:
            provider_id = tool.provider_instance_id
            if tool.source == "mcp" and provider_id is not None:
                source_types[tool.id] = sorted(types_by_provider.get(provider_id, ()))
            elif tool.source == "local" and provider_id is None:
                source_types[tool.id] = ["system"] if "system" in tool.domains else []
            elif tool.source == "local" and tool.provider_instance is not None:
                config = tool.provider_instance.config or {}
                provider_domain = LocalProviderKind.to_domain(str(config.get("provider_kind") or "").strip().lower())
                source_types[tool.id] = [provider_domain.removeprefix("collection.")] if provider_domain else []
        return source_types

    async def probe_mcp_provider(self, provider_instance_id: UUID) -> Dict[str, Any]:
        """
        Fetch tools from one MCP provider without writing into discovered_tools.
        Used as a sandbox/verification step before publication.
        """
        provider = await self._get_mcp_provider(provider_instance_id)
        auth_headers = await self._direct_auth_headers(provider)
        tools = await self._fetch_mcp_tools(provider.url, auth_headers)
        preview: List[Dict[str, Any]] = []
        for tool in tools:
            name = str(tool.get("name") or "").strip()
            if not name:
                continue
            discovered = parse_discovered_operation(
                tool_name=name,
                description=tool.get("description"),
                input_schema=tool.get("inputSchema"),
                output_schema=tool.get("outputSchema"),
                trust_runtime_metadata=False,
            )
            preview.append(
                {
                    "slug": discovered.name,
                    "name": discovered.name,
                    "description": discovered.description,
                    "has_input_schema": bool(discovered.input_schema),
                    "has_output_schema": bool(discovered.output_schema),
                }
            )
        return {
            "provider_instance_id": str(provider.id),
            "provider_slug": provider.slug,
            "provider_url": provider.url,
            "tools_count": len(preview),
            "tools": preview,
        }

    async def onboard_mcp_provider(
        self,
        *,
        provider_instance_id: UUID,
        enable_all_in_runtime: bool = False,
        include_local: bool = False,
    ) -> Dict[str, Any]:
        """
        One-step onboarding flow:
        1) Probe provider (sandbox check)
        2) Scoped rescan for this provider (optionally with local tools)
        3) Optionally enable discovered tools in runtime for this provider
        """
        probe = await self.probe_mcp_provider(provider_instance_id)
        rescan_stats = await self.rescan(
            include_local=include_local,
            provider_instance_id=provider_instance_id,
        )

        linked_tools_updated = 0
        if enable_all_in_runtime:
            linked_tools_updated = await self._set_provider_runtime_publication(
                provider_instance_id=provider_instance_id,
                use_in_runtime=True,
            )

        total_active, runtime_enabled_tools = await self._count_provider_tools(provider_instance_id)
        return {
            "provider_instance_id": str(provider_instance_id),
            "enable_all_in_runtime": bool(enable_all_in_runtime),
            "probe_tools_count": probe["tools_count"],
            "rescan_stats": rescan_stats,
            "enabled_updated": linked_tools_updated,
            "runtime_enabled_tools": runtime_enabled_tools,
            "linked_tools_updated": linked_tools_updated,
            "active_discovered_tools": total_active,
            "published_tools": runtime_enabled_tools,
        }

    # ── Local scan ─────────────────────────────────────────────────────────

    # Internal runtime tools that should NOT appear in discovered_tools
    # (currently empty — all collection tools are public)
    INTERNAL_TOOL_SLUGS: frozenset[str] = frozenset()

    async def _scan_local_tools(self, now: datetime) -> int:
        """Upsert local handlers into discovered_tools per local service provider."""
        handlers = ToolRegistry.list_all()
        local_providers = await self._load_local_service_providers()
        count = 0
        for provider_kind, provider in local_providers.items():
            provider_domain = self._provider_kind_to_domain(provider_kind)
            if not provider_domain:
                continue
            for handler in handlers:
                if handler.slug in self.INTERNAL_TOOL_SLUGS:
                    continue

                descriptor = handler.to_mcp_descriptor()
                domains = descriptor.get("domains", []) or getattr(handler, "domains", []) or []
                if provider_domain not in domains:
                    continue

                discovered = parse_discovered_operation(
                    tool_name=handler.slug,
                    description=(descriptor.get("description") or handler.description),
                    input_schema=descriptor.get("inputSchema"),
                    output_schema=descriptor.get("outputSchema"),
                )
                await self._upsert(
                    slug=discovered.name,
                    name=handler.name,
                    description=discovered.description,
                    source="local",
                    provider_instance_id=provider.id,
                    domains=domains,
                    input_schema=discovered.input_schema,
                    output_schema=discovered.output_schema,
                    risk_level=discovered.reported_risk_level,
                    now=now,
                )
                count += 1
        return count

    async def _scan_system_tools(self, now: datetime) -> int:
        """Upsert system tools (domains=['system']) as global discovered entries.

        System tools have provider_instance_id=NULL so they are available to
        all agents regardless of collection bindings.
        """
        handlers = ToolRegistry.list_all()
        count = 0
        for handler in handlers:
            if handler.slug in self.INTERNAL_TOOL_SLUGS:
                continue
            domains = getattr(handler, "domains", []) or []
            if "system" not in domains:
                continue
            descriptor = handler.to_mcp_descriptor()
            discovered = parse_discovered_operation(
                tool_name=handler.slug,
                description=(descriptor.get("description") or handler.description),
                input_schema=descriptor.get("inputSchema"),
                output_schema=descriptor.get("outputSchema"),
            )
            await self._upsert(
                slug=discovered.name,
                name=handler.name,
                description=discovered.description,
                source="local",
                provider_instance_id=None,
                domains=domains,
                input_schema=discovered.input_schema,
                output_schema=discovered.output_schema,
                risk_level=discovered.reported_risk_level,
                now=now,
            )
            count += 1
        return count

    async def _load_local_service_providers(self) -> Dict[str, ToolInstance]:
        stmt = select(ToolInstance).where(
            ToolInstance.is_active.is_(True),
            ToolInstance.connector_type == "mcp",
            ToolInstance.placement == "local",
        )
        result = await self.session.execute(stmt)
        providers = list(result.scalars().all())
        mapping: Dict[str, ToolInstance] = {}
        for provider in providers:
            provider_kind = str((provider.config or {}).get("provider_kind") or "").strip().lower()
            if provider_kind in LocalProviderKind.known_kinds():
                mapping[provider_kind] = provider
        return mapping

    @staticmethod
    def _provider_kind_to_domain(provider_kind: str) -> Optional[str]:
        return LocalProviderKind.to_domain(provider_kind)

    # ── MCP scan ───────────────────────────────────────────────────────────

    async def _scan_mcp_providers(
        self,
        now: datetime,
        *,
        provider_instance_id: Optional[UUID],
    ) -> Tuple[int, List[UUID]]:
        """Scan MCP providers and upsert their tools."""
        providers = await self._load_mcp_providers(provider_instance_id)

        total = 0
        scanned_provider_ids: List[UUID] = []
        failed_providers: List[Dict[str, str]] = []
        for provider in providers:
            try:
                if not provider.url:
                    raise ValueError("MCP provider has no URL configured")
                auth_headers = await self._direct_auth_headers(provider)
                tools = await self._fetch_mcp_tools(provider.url, auth_headers)
                for tool in tools:
                    tool_name = tool.get("name", "")
                    if not tool_name:
                        continue

                    discovered = parse_discovered_operation(
                        tool_name=tool_name,
                        description=tool.get("description", ""),
                        input_schema=tool.get("inputSchema"),
                        output_schema=tool.get("outputSchema"),
                        annotations=tool.get("annotations"),
                        trust_runtime_metadata=False,
                    )
                    await self._upsert(
                        slug=discovered.name,
                        name=discovered.name,
                        description=discovered.description,
                        source="mcp",
                        provider_instance_id=provider.id,
                        # Discovery is only the provider's raw capability snapshot.
                        # A collection binding is resolved later from
                        # collection -> data instance -> provider; copying a
                        # collection domain onto every provider tool makes the
                        # snapshot stale and turns a relationship into magic.
                        domains=[],
                        input_schema=discovered.input_schema,
                        output_schema=discovered.output_schema,
                        risk_level=discovered.reported_risk_level,
                        now=now,
                    )
                    total += 1
                scanned_provider_ids.append(provider.id)
            except Exception as e:
                logger.exception("MCP scan failed for provider %s (%s)", provider.slug, provider.url)
                failed_providers.append(
                    {
                        "provider_instance_id": str(provider.id),
                        "provider_slug": str(provider.slug),
                        "error": str(e),
                    }
                )
        self._last_mcp_scan_failures = failed_providers
        return total, scanned_provider_ids

    async def _load_mcp_providers(self, provider_instance_id: Optional[UUID]) -> Sequence[ToolInstance]:
        if provider_instance_id is None:
            stmt = (
                select(ToolInstance)
                .where(
                    ToolInstance.is_active == True,
                    ToolInstance.connector_type == "mcp",
                )
            )
            result = await self.session.execute(stmt)
            providers = list(result.scalars().all())
            return [provider for provider in providers if self._is_discovery_mcp_provider(provider)]
        provider = await self._get_mcp_provider(provider_instance_id)
        return [provider]

    async def _get_mcp_provider(self, provider_instance_id: UUID) -> ToolInstance:
        stmt = select(ToolInstance).where(ToolInstance.id == provider_instance_id)
        result = await self.session.execute(stmt)
        provider = result.scalar_one_or_none()
        if provider is None:
            raise ValueError(f"MCP provider instance '{provider_instance_id}' not found")
        if not self._is_discovery_mcp_provider(provider):
            raise ValueError(
                f"Instance '{provider.slug}' is not MCP discovery provider "
                f"(got {getattr(provider, 'connector_type', None)}/"
                f"{getattr(provider, 'instance_kind', None)}/"
                f"{getattr(provider, 'domain', None)})"
            )
        if not provider.is_active:
            raise ValueError(f"MCP provider instance '{provider.slug}' is inactive")
        if not provider.url:
            raise ValueError(f"MCP provider instance '{provider.slug}' has empty url")
        return provider

    @staticmethod
    def _is_discovery_mcp_provider(instance: ToolInstance) -> bool:
        """Discovery should allow MCP remote providers even with non-`mcp` provider_kind."""
        connector_type = str(getattr(instance, "connector_type", "") or "").strip().lower()
        if connector_type and connector_type != "mcp":
            return False
        if not connector_type and str(getattr(instance, "instance_kind", "") or "").strip().lower() != "service":
            return False

        placement = str(getattr(instance, "placement", "") or "").strip().lower()
        if placement == "local":
            return is_mcp_service_instance(instance)

        # Remote MCP providers (e.g. netbox/dbhub) are eligible for discovery by connector type.
        if connector_type == "mcp":
            return True
        # Backward compatibility: legacy tests/fixtures identify MCP service by provider_kind=mcp.
        return is_mcp_service_instance(instance)

    # ── MCP protocol ───────────────────────────────────────────────────────

    async def _direct_auth_headers(self, provider: ToolInstance) -> Dict[str, str]:
        """Transport auth headers for a direct-mode MCP provider.

        Discovery and health checks are platform-level operations outside any
        chat run, so only the static provider credential applies here; per-run
        header credentials (e.g. dcplaner's X-Action-Token) are chat-scoped
        and are attached by the runtime executor instead.
        """
        if not is_direct_mcp_provider(provider):
            return {}
        from app.services.credential_service import CredentialService

        cred_service = CredentialService(self.session)
        decrypted = await cred_service.resolve_credentials(
            instance_id=provider.id,
            strategy="PLATFORM_FIRST",
        )
        if decrypted is None:
            logger.warning(
                "mcp_direct_provider_credential_missing provider=%s provider_instance_id=%s",
                provider.slug,
                provider.id,
            )
            return {}
        return transport_auth_headers(decrypted.auth_type, decrypted.payload)

    @staticmethod
    async def _fetch_mcp_tools(
        provider_url: str,
        auth_headers: Optional[Dict[str, str]] = None,
    ) -> List[Dict[str, Any]]:
        return await mcp_list_tools(
            provider_url=provider_url,
            timeout_s=30,
            auth_headers=auth_headers or None,
        )

    # ── Upsert / lifecycle ─────────────────────────────────────────────────

    async def _upsert(
        self,
        *,
        slug: str,
        name: str,
        description: Optional[str],
        source: str,
        provider_instance_id: Optional[UUID],
        domains: List[str],
        input_schema: Optional[Dict[str, Any]],
        output_schema: Optional[Dict[str, Any]],
        risk_level: Optional[str],
        now: datetime,
    ) -> None:
        """Upsert a discovered tool row.

        Handles both partial unique indexes:
        - uq_discovered_slug_provider (slug, provider_instance_id) WHERE provider_instance_id IS NOT NULL
        - uq_discovered_local_slug_null_provider (slug) WHERE provider_instance_id IS NULL
        """
        effective_risk = _normalize_policy_risk(risk_level)
        stmt = pg_insert(DiscoveredTool).values(
            slug=slug,
            name=name,
            description=description,
            source=source,
            provider_instance_id=provider_instance_id,
            domains=domains,
            input_schema=input_schema,
            output_schema=output_schema,
            risk_level=effective_risk,
            is_active=True,
            last_seen_at=now,
            updated_at=now,
        )
        if provider_instance_id is not None:
            stmt = stmt.on_conflict_do_update(
                index_elements=["slug", "provider_instance_id"],
                index_where=DiscoveredTool.provider_instance_id.isnot(None),
                set_={
                    "name": name,
                    "description": description,
                    "domains": domains,
                    "input_schema": input_schema,
                    "output_schema": output_schema,
                    "risk_level": func.coalesce(DiscoveredTool.risk_level, effective_risk),
                    "is_active": True,
                    "last_seen_at": now,
                    "updated_at": now,
                },
            )
        else:
            stmt = stmt.on_conflict_do_update(
                index_elements=["slug"],
                index_where=DiscoveredTool.provider_instance_id.is_(None),
                set_={
                    "name": name,
                    "description": description,
                    "domains": domains,
                    "input_schema": input_schema,
                    "output_schema": output_schema,
                    "risk_level": func.coalesce(DiscoveredTool.risk_level, effective_risk),
                    "is_active": True,
                    "last_seen_at": now,
                    "updated_at": now,
                },
            )
        await self.session.execute(stmt)

    async def _mark_stale(
        self,
        scan_time: datetime,
        *,
        include_local: bool,
        full_mcp_scan: bool,
        scanned_provider_ids: List[UUID],
        failed_provider_ids: List[UUID],
    ) -> int:
        """Mark tools not seen in current scan scope as inactive."""
        predicates = []
        if include_local:
            # Local scan covers both provider-bound local collection tools and
            # global system tools. Stale provider_instance_id=NULL rows must be
            # deactivated too, otherwise legacy global entries survive forever
            # and leak into runtime prompts as fake system tools.
            predicates.append(DiscoveredTool.source == "local")
        if full_mcp_scan:
            mcp_scope = DiscoveredTool.source == "mcp"
            if failed_provider_ids:
                mcp_scope = mcp_scope & or_(
                    DiscoveredTool.provider_instance_id.is_(None),
                    DiscoveredTool.provider_instance_id.not_in(failed_provider_ids),
                )
            predicates.append(mcp_scope)
        elif scanned_provider_ids:
            predicates.append(
                (DiscoveredTool.source == "mcp")
                & (DiscoveredTool.provider_instance_id.in_(scanned_provider_ids))
            )
        if not predicates:
            return 0

        stmt = (
            update(DiscoveredTool)
            .where(
                DiscoveredTool.is_active == True,  # noqa: E712
                DiscoveredTool.last_seen_at < scan_time,
                or_(*predicates),
            )
            .values(is_active=False, updated_at=scan_time)
        )
        result = await self.session.execute(stmt)
        return result.rowcount

    async def _delete_inactive_tools(self) -> int:
        """Hard-delete inactive discovered tool snapshots after each rescan."""
        stmt = delete(DiscoveredTool).where(
            DiscoveredTool.is_active == False,  # noqa: E712
            DiscoveredTool.risk_level.is_(None),
        )
        result = await self.session.execute(stmt)
        return int(result.rowcount or 0)

    async def _count_provider_tools(self, provider_instance_id: UUID) -> Tuple[int, int]:
        base_filter = (
            DiscoveredTool.source == "mcp",
            DiscoveredTool.provider_instance_id == provider_instance_id,
            DiscoveredTool.is_active == True,  # noqa: E712
        )

        total_stmt = select(func.count()).select_from(DiscoveredTool).where(*base_filter)
        total = int((await self.session.execute(total_stmt)).scalar_one() or 0)
        published = total
        return total, published

    async def _set_provider_runtime_publication(
        self,
        *,
        provider_instance_id: UUID,
        use_in_runtime: bool,
    ) -> int:
        """
        Compatibility hook for onboarding flow.

        Runtime publication now depends on tool-linking lifecycle; direct mass-publish
        is intentionally a no-op until explicit publication pipeline is reintroduced.
        """
        _ = provider_instance_id, use_in_runtime
        return 0
