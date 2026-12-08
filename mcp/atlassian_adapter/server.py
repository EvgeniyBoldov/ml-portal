"""Atlassian profile of the shared Portal MCP adapter."""
from __future__ import annotations

import json
import logging
import os
from typing import Any

from helpers.adapter_auth import AuthProfile
from helpers.adapter_policy import ToolPolicy
from helpers.mcp_adapter import AdapterConfig, MCPAdapter
from atlassian_adapter.source_runtime import PortalAtlassianAdapter, build_upstream_app

DEFAULT_RISK_DESCRIPTORS = {
    "jira_search": {"x-runtime": {"risk_level": "safe"}},
    "jira_get_issue": {"x-runtime": {"risk_level": "safe"}},
    "jira_get_project_issues": {"x-runtime": {"risk_level": "safe"}},
    "jira_create_issue": {"x-runtime": {"risk_level": "risky"}},
    "jira_update_issue": {
        "description": "Update issue fields. Pass fields as a JSON object string.",
        "x-runtime": {"risk_level": "risky"},
    },
    "confluence_search": {"x-runtime": {"risk_level": "safe"}},
    "confluence_get_page": {"x-runtime": {"risk_level": "safe"}},
}
DEFAULT_TOOLS = ",".join(DEFAULT_RISK_DESCRIPTORS)
ENABLED_TOOLS = frozenset(
    name.strip() for name in (os.environ.get("ATLASSIAN_MCP_ENABLED_TOOLS", "").strip() or DEFAULT_TOOLS).split(",")
    if name.strip()
)
BROKER_TIMEOUT_SECONDS = int(os.environ.get("MCP_SECRET_BROKER_TIMEOUT_SECONDS", "10"))


class AtlassianToolPolicy(ToolPolicy):
    def validate_arguments(self, name: str, arguments: dict[str, Any]) -> None:
        if name not in {"jira_create_issue", "jira_update_issue"}:
            return
        if "attachments" in arguments:
            raise ValueError("Jira issue writes accept issue fields only")
        # The native update tool expands both JSON objects into SDK keyword arguments.
        for key in ("fields", "additional_fields"):
            value = arguments.get(key)
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError:
                    raise ValueError(f"{key} must be a JSON object string") from None
            if isinstance(value, dict) and "attachments" in value:
                raise ValueError("Jira issue writes accept issue fields only")

    def decorate(self, tool: dict[str, Any]) -> dict[str, Any]:
        result = super().decorate(tool)
        if result.get("name") == "jira_update_issue":
            result["inputSchema"].get("properties", {}).pop("attachments", None)
        return result


def _build_app() -> MCPAdapter:
    from atlassian_adapter.diagnostics import AtlassianAuthDiagnostics

    # Uvicorn configures its own loggers; explicitly enable our safe diagnostics.
    for name in ("mcp.adapter", "mcp.adapter_auth", "mcp.credential_broker", "mcp.atlassian_auth"):
        logging.getLogger(name).setLevel(logging.INFO)
    upstream = AtlassianAuthDiagnostics(build_upstream_app())
    descriptors = dict(DEFAULT_RISK_DESCRIPTORS)
    configured_descriptors = json.loads(os.environ.get("MCP_ADAPTER_TOOL_DESCRIPTORS") or "{}")
    if not isinstance(configured_descriptors, dict):
        raise ValueError("MCP_ADAPTER_TOOL_DESCRIPTORS must be an object keyed by tool name")
    descriptors.update(configured_descriptors)
    return PortalAtlassianAdapter(AdapterConfig(
        name="portal-atlassian-mcp-adapter",
        policy=AtlassianToolPolicy(ENABLED_TOOLS, descriptors),
        auth_profile=AuthProfile(),
        timeout_s=float(os.environ.get("ATLASSIAN_MCP_TIMEOUT_SECONDS", "120")),
        broker_timeout_s=BROKER_TIMEOUT_SECONDS,
        allow_raw_credentials=False,
        discovery_headers={},
    ), upstream_app=upstream)


app = _build_app()
