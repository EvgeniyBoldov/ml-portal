"""Transport authentication for direct-mode MCP providers.

MCP providers connect in one of two modes (``tool_instances.mcp_connection_mode``):

- ``adapter`` (default): the platform runs a shim that adapts an external
  REST API to MCP. Credentials belong to the data source and reach the shim
  per call through the credential broker (``instance_context`` arguments).
- ``direct``: the provider is a native external MCP server (e.g. dcplaner).
  The platform talks to it over HTTP with authentication at the transport
  level, in two independent layers:

  1. a static provider credential stored on the MCP provider instance
     (platform-owned), delivered as an ``Authorization`` header on every
     request — discovery, health checks and runtime;
  2. optional per-run header credentials supplied through A2A run-scoped
     overrides (e.g. dcplaner's per-chat ``X-Action-Token``), delivered as
     arbitrary named headers for the lifetime of one chat/run only.

This module keeps the header mapping in one place so discovery, health
checks and the runtime executor stay consistent.
"""
from __future__ import annotations

import base64
import re
from typing import Any, Dict, Mapping

MCP_CONNECTION_MODE_ADAPTER = "adapter"
MCP_CONNECTION_MODE_DIRECT = "direct"

# RFC 7230 token production; rejects crafted header names (CRLF injection).
_HTTP_HEADER_NAME_RE = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")


def mcp_connection_mode(instance: Any) -> str:
    """Return the normalized connection mode of an instance (default: adapter)."""
    mode = str(
        getattr(instance, "mcp_connection_mode", MCP_CONNECTION_MODE_ADAPTER)
        or MCP_CONNECTION_MODE_ADAPTER
    ).strip().lower()
    if mode not in (MCP_CONNECTION_MODE_ADAPTER, MCP_CONNECTION_MODE_DIRECT):
        return MCP_CONNECTION_MODE_ADAPTER
    return mode


def is_direct_mcp_provider(instance: Any) -> bool:
    """True when the instance is configured for direct (native) MCP connection."""
    return mcp_connection_mode(instance) == MCP_CONNECTION_MODE_DIRECT


def transport_auth_headers(auth_type: str, payload: Mapping[str, Any]) -> Dict[str, str]:
    """Map a stored provider credential to HTTP transport headers.

    Direct-mode credentials are delivered as ``Authorization`` headers:
    bearer/token/oauth/api_key as ``Bearer <token>``, basic as
    ``Basic <base64(user:pass)>``. Returns an empty dict when the payload
    carries no usable secret.
    """
    payload = payload or {}
    normalized = str(auth_type or "").strip().lower()
    if normalized == "basic":
        username = str(payload.get("username") or "")
        if not username:
            return {}
        password = str(payload.get("password") or "")
        raw = f"{username}:{password}".encode("utf-8")
        return {"Authorization": f"Basic {base64.b64encode(raw).decode('ascii')}"}
    token = str(
        payload.get("access_token") or payload.get("token") or payload.get("api_key") or ""
    ).strip()
    if not token:
        return {}
    return {"Authorization": f"Bearer {token}"}


def run_credential_headers(auth_type: str, payload: Mapping[str, Any]) -> Dict[str, str]:
    """Map a run-scoped credential override to an extra HTTP header.

    The payload must name the header explicitly, e.g.
    ``{"token": "<value>", "header": "X-Action-Token"}``. This keeps the
    mechanism generic: every direct MCP provider can require its own
    per-chat header without platform code changes.

    Raises ``ValueError`` (with a message that never contains the secret)
    when the payload cannot be turned into a safe header.
    """
    payload = payload or {}
    header = str(payload.get("header") or "").strip()
    if not header:
        raise ValueError(
            "Run credential payload must name a 'header' key for direct MCP providers"
        )
    if not _HTTP_HEADER_NAME_RE.fullmatch(header):
        raise ValueError("Run credential 'header' is not a valid HTTP header name")
    if header.lower() in {"mcp-session-id", "mcp-protocol-version"}:
        raise ValueError("Run credentials cannot use MCP session or protocol headers")
    value = payload.get("token") or payload.get("access_token") or payload.get("api_key")
    value = str(value or "").strip()
    if not value:
        raise ValueError("Run credential payload must carry a 'token' value")
    if "\r" in value or "\n" in value:
        raise ValueError("Run credential token must not contain line breaks")
    return {header: value}


def auth_header_secret_values(headers: Mapping[str, str]) -> tuple[str, ...]:
    """Header values that must never appear in diagnostics or logs."""
    return tuple(str(value) for value in headers.values() if value)