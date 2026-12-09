"""Portal MCP connector for tool policy and per-call credential exchange."""
from __future__ import annotations

import json
import logging
import os
from typing import Any

from helpers.adapter_policy import ToolPolicy, enabled_tool_names
from helpers.observability import _safe_log_atom, normalize_request_id
from helpers.secret_broker import ResolvedCredential as ResolvedCredential
from helpers.secret_broker import SecretBrokerClient, extract_credential_access

logger = logging.getLogger("mcp.adapter_auth")


def configured_tool_policy(
    tools: list[dict[str, Any]], *, allowlist_env: str = "MCP_ADAPTER_ENABLED_TOOLS",
) -> ToolPolicy:
    """Build the discovery and dispatch policy for a local tool catalog."""
    descriptor_env = "MCP_ADAPTER_TOOL_DESCRIPTORS"
    overrides = json.loads(os.environ.get(descriptor_env) or "{}")
    if not isinstance(overrides, dict) or any(not isinstance(value, dict) for value in overrides.values()):
        raise ValueError(f"{descriptor_env} must be a JSON object keyed by tool name")

    descriptors = {
        tool["name"]: {
            "x-runtime": tool.get("inputSchema", {}).get("x-runtime"),
            **overrides.get(tool["name"], {}),
        }
        for tool in tools
    }
    return ToolPolicy(enabled_tool_names(allowlist_env, descriptors), descriptors)


def configured_broker_url() -> str:
    base_url = os.environ.get("MCP_CREDENTIAL_BROKER_BASE_URL", "http://api:8000").rstrip("/")
    path = os.environ.get("MCP_CREDENTIAL_BROKER_RESOLVE_PATH", "/api/v1/internal/mcp/credentials/resolve")
    return base_url + path


async def resolve_request_credential(
    arguments: dict[str, Any], *, timeout_s: int = 10, allow_raw: bool = False,
    request_id: str = "", server: str = "mcp", tool: str = "",
    trusted_broker_url: str | None = None,
) -> ResolvedCredential:
    access = extract_credential_access(arguments)
    request_id = normalize_request_id(request_id)
    context = arguments.get("instance_context")
    context = context if isinstance(context, dict) else {}
    nested_access = context.get("credential_access")
    top_level_access = arguments.get("credential_access")
    logger.info(
        "mcp_credential_context_received request_id=%s server=%s tool=%s access_present=%s "
        "top_level_access_type=%s nested_access_type=%s instance_context_type=%s "
        "token_present=%s resolve_url_present=%s data_instance_id=%s provider_instance_id=%s",
        request_id,
        _safe_log_atom(server),
        _safe_log_atom(tool),
        access is not None,
        type(top_level_access).__name__ if top_level_access is not None else "missing",
        type(nested_access).__name__ if nested_access is not None else "missing",
        type(arguments.get("instance_context")).__name__ if arguments.get("instance_context") is not None else "missing",
        bool(access and str(access.get("token") or "").strip()),
        bool(access and str(access.get("resolve_url") or "").strip()),
        _safe_log_atom(context.get("data_instance_id")),
        _safe_log_atom(context.get("provider_instance_id")),
    )
    if access is not None:
        if trusted_broker_url is not None and access.get("resolve_url") != trusted_broker_url:
            raise ValueError("Credential reference does not target the configured Portal broker")
        # Broker failure must never select a different credential or raw payload.
        return await SecretBrokerClient(timeout_s=timeout_s).resolve(
            access,
            request_id=request_id,
            server=server,
            tool=tool,
            data_instance_id=str(context.get("data_instance_id") or ""),
            provider_instance_id=str(context.get("provider_instance_id") or ""),
        )
    context = arguments.get("instance_context")
    if allow_raw and os.environ.get("ENV", "production").lower() in {"local", "dev", "development"}:
        if isinstance(context, dict) and isinstance(context.get("credentials"), dict):
            return ResolvedCredential(
                credential_id="", instance_id="", auth_type=str(context.get("auth_type") or ""),
                owner_type="", payload=dict(context["credentials"]), expires_at=0,
            )
    logger.warning(
        "mcp_credential_context_missing request_id=%s server=%s tool=%s "
        "top_level_access_type=%s nested_access_type=%s instance_context_type=%s",
        request_id,
        _safe_log_atom(server),
        _safe_log_atom(tool),
        type(top_level_access).__name__ if top_level_access is not None else "missing",
        type(nested_access).__name__ if nested_access is not None else "missing",
        type(arguments.get("instance_context")).__name__ if arguments.get("instance_context") is not None else "missing",
    )
    raise ValueError("A broker credential_access context is required")
