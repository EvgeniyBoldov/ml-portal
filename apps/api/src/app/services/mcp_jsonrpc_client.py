from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any, Dict, Optional

import httpx
from app.core.http.tls import outbound_http_verify
from portal_mcp_contract import MCPFailure, MCPFailureCategory, MCPFailureKind, is_sensitive_key, normalize_failure, public_user_message, safe_diagnostic


MCP_ACCEPT_HEADER = "application/json, text/event-stream"
MCP_PROTOCOL_VERSION = "2024-11-05"
MCP_INITIALIZED_NOTIFICATION = {"jsonrpc": "2.0", "method": "notifications/initialized"}


class MCPCallFailure(ValueError):
    """Safe exception text with the normalized provider diagnosis attached."""

    def __init__(self, failure: Dict[str, Any]) -> None:
        self.mcp_failure = failure
        super().__init__(failure.get("user_message") or "The MCP source request failed.")


def _mcp_argument_secrets(value: Any, *, key: str = "") -> tuple[str, ...]:
    secrets: list[str] = []
    if isinstance(value, dict):
        for child_key, child in value.items():
            normalized_key = str(child_key).lower()
            if isinstance(child, str) and (is_sensitive_key(normalized_key) or normalized_key in {"dsn", "db_dsn"}):
                secrets.append(child)
            else:
                secrets.extend(_mcp_argument_secrets(child, key=normalized_key))
    elif isinstance(value, list):
        for child in value:
            secrets.extend(_mcp_argument_secrets(child, key=key))
    return tuple(item for item in secrets if item)


def _mcp_http_verify() -> bool | str:
    return outbound_http_verify()


def _mcp_request_headers(
    auth_headers: Optional[Dict[str, str]] = None,
    **extra: str,
) -> Dict[str, str]:
    """Base JSON-RPC headers plus optional transport auth headers (direct mode)."""
    headers: Dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": MCP_ACCEPT_HEADER,
        **extra,
    }
    if auth_headers:
        headers.update(auth_headers)
    return headers


def parse_mcp_response(body: str, *, request_id: int | str) -> Dict[str, Any]:
    payload = (body or "").strip()
    if not payload:
        raise ValueError("Empty MCP response body")
    try:
        parsed = json.loads(payload)
        if not isinstance(parsed, dict):
            raise ValueError("MCP response root must be an object")
        return parsed
    except json.JSONDecodeError:
        pass

    data_lines: list[str] = []
    saw_sse_data = False
    for line in [*payload.splitlines(), ""]:
        if line.startswith("data:"):
            saw_sse_data = True
            data_lines.append(line[len("data:"):].lstrip(" "))
        elif not line and data_lines:
            message = "\n".join(data_lines).strip()
            data_lines.clear()
            if not message:
                continue
            parsed = json.loads(message)
            if (
                isinstance(parsed, dict)
                and parsed.get("id") == request_id
                and ("result" in parsed or "error" in parsed)
            ):
                return parsed
    if saw_sse_data:
        raise ValueError("MCP event stream does not contain a response for the request")

    start = payload.find("{")
    if start >= 0:
        parsed = json.loads(payload[start:])
        if not isinstance(parsed, dict):
            raise ValueError("MCP response root must be an object")
        return parsed
    raise ValueError("Unable to parse MCP response body")


@dataclass(frozen=True, slots=True)
class MCPInitialization:
    session_id: str | None
    protocol_version: str | None

    def headers(self) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        if self.session_id:
            headers["mcp-session-id"] = self.session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        return headers


async def _initialize_mcp_client(
    client: httpx.AsyncClient,
    provider_url: str,
    auth_headers: Optional[Dict[str, str]],
) -> MCPInitialization:
    response = await client.post(
        provider_url,
        headers=_mcp_request_headers(auth_headers),
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "ml-portal", "version": "1.0"},
            },
        },
    )
    response.raise_for_status()
    payload = parse_mcp_response(response.text, request_id=1)
    if isinstance(payload.get("error"), dict):
        code = payload["error"].get("code")
        suffix = f" (code {code})" if isinstance(code, int) else ""
        raise ValueError(f"MCP initialize failed{suffix}")
    result = payload.get("result")
    if not isinstance(result, dict):
        raise ValueError("MCP initialize response does not contain a result object")
    initialization = MCPInitialization(response.headers.get("mcp-session-id"), result.get("protocolVersion"))
    notification = await client.post(
        provider_url,
        headers=_mcp_request_headers(auth_headers, **initialization.headers()),
        json=MCP_INITIALIZED_NOTIFICATION,
    )
    # Some older shims return a JSON-RPC body even though this is a notification.
    notification.raise_for_status()
    return initialization


async def mcp_initialize(
    *,
    provider_url: str,
    timeout_s: int = 20,
    auth_headers: Optional[Dict[str, str]] = None,
) -> MCPInitialization:
    async with httpx.AsyncClient(timeout=timeout_s, verify=_mcp_http_verify()) as client:
        return await _initialize_mcp_client(client, provider_url, auth_headers)


async def mcp_list_tools(
    *,
    provider_url: str,
    timeout_s: int = 30,
    auth_headers: Optional[Dict[str, str]] = None,
) -> list[Dict[str, Any]]:
    """Initialize the MCP connection and collect all pages of tools."""
    async with (
        asyncio.timeout(timeout_s),
        httpx.AsyncClient(timeout=timeout_s, verify=_mcp_http_verify()) as client,
    ):
        initialization = await _initialize_mcp_client(client, provider_url, auth_headers)
        headers = _mcp_request_headers(auth_headers, **initialization.headers())
        tools: list[Dict[str, Any]] = []
        seen_cursors: set[str] = set()
        params: Dict[str, str] = {}
        while True:
            request_id = 2 + len(seen_cursors)
            response = await client.post(
                provider_url,
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "tools/list",
                    "params": params,
                },
            )
            response.raise_for_status()
            payload = parse_mcp_response(response.text, request_id=request_id)
            if isinstance(payload.get("error"), dict):
                code = payload["error"].get("code")
                suffix = f" (code {code})" if isinstance(code, int) else ""
                raise ValueError(f"MCP tools/list failed{suffix}")
            result = payload.get("result")
            if not isinstance(result, dict):
                raise ValueError("MCP tools/list response does not contain a result object")
            page = result.get("tools")
            if not isinstance(page, list) or not all(isinstance(tool, dict) for tool in page):
                raise ValueError("MCP tools/list response does not contain a valid tools array")
            tools.extend(page)
            cursor = result.get("nextCursor")
            if cursor is None:
                return tools
            if not isinstance(cursor, str) or cursor in seen_cursors:
                raise ValueError("MCP tools/list returned an invalid or repeated cursor")
            seen_cursors.add(cursor)
            params = {"cursor": cursor}


async def mcp_call_tool(
    *,
    provider_url: str,
    session_id: str | None,
    tool_name: str,
    protocol_version: str | None = None,
    arguments: Optional[Dict[str, Any]] = None,
    timeout_s: int = 30,
    auth_headers: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    # Auth header values (direct-mode transport credentials) must never leak
    # into diagnostics either.
    _secrets = _mcp_argument_secrets(arguments or {}) + tuple(
        str(value) for value in (auth_headers or {}).values() if value
    )
    async with httpx.AsyncClient(timeout=timeout_s, verify=_mcp_http_verify()) as client:
        try:
            response = await client.post(
                provider_url,
                headers=_mcp_request_headers(auth_headers, **MCPInitialization(session_id, protocol_version).headers()),
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": tool_name,
                        "arguments": arguments or {},
                    },
                },
            )
        except httpx.HTTPError as exc:
            category = (
                MCPFailureCategory.AVAILABILITY
                if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError))
                else MCPFailureCategory.UNKNOWN
            )
            raise MCPCallFailure(MCPFailure(
                kind=MCPFailureKind.TRANSPORT,
                category=category,
                code=type(exc).__name__,
                message=type(exc).__name__,
                details={"exception_type": type(exc).__name__},
                stage="tools_call",
                user_message=public_user_message(category),
            ).bounded_dump()) from exc
        if response.status_code >= 400:
            category = {
                401: MCPFailureCategory.AUTH,
                403: MCPFailureCategory.ACCESS,
                429: MCPFailureCategory.RATE_LIMIT,
                502: MCPFailureCategory.AVAILABILITY,
                503: MCPFailureCategory.AVAILABILITY,
                504: MCPFailureCategory.AVAILABILITY,
            }.get(response.status_code, MCPFailureCategory.UNKNOWN)
            secrets = _secrets
            try:
                source_details: Any = json.loads(response.content[:24000])
            except (ValueError, UnicodeDecodeError):
                source_details = response.text[:24000]
            failure = MCPFailure(
                kind=MCPFailureKind.HTTP,
                category=category,
                code=f"http_{response.status_code}",
                message=f"MCP request returned HTTP {response.status_code}",
                details=safe_diagnostic(source_details, secrets=secrets),
                stage="tools_call",
                http_status=response.status_code,
                user_message=public_user_message(category),
            ).bounded_dump()
            raise MCPCallFailure(failure)
        try:
            payload = parse_mcp_response(response.text, request_id=2)
        except Exception as exc:
            failure = MCPFailure(
                kind=MCPFailureKind.PROTOCOL,
                category=MCPFailureCategory.UNKNOWN,
                code=type(exc).__name__,
                message="MCP source returned an invalid response",
                details={"exception_type": type(exc).__name__},
                stage="tools_call",
                user_message=public_user_message(MCPFailureCategory.UNKNOWN),
            ).bounded_dump()
            raise MCPCallFailure(failure) from exc
        if payload.get("error"):
            error = payload["error"] if isinstance(payload["error"], dict) else {}
            secrets = _secrets
            failure = normalize_failure(error.get("data"), secrets=secrets)
            if failure is None:
                category = MCPFailureCategory.INPUT if error.get("code") == -32602 else MCPFailureCategory.UNKNOWN
                failure = MCPFailure(
                    kind=MCPFailureKind.RPC, category=category,
                    code=safe_diagnostic(error.get("code"), secrets=secrets) if error.get("code") is not None else None,
                    message=str(safe_diagnostic(error.get("message") or "MCP RPC error", secrets=secrets)),
                    details=safe_diagnostic(error.get("data"), secrets=secrets),
                    rpc_code=safe_diagnostic(error.get("code"), secrets=secrets), rpc_data=safe_diagnostic(error.get("data"), secrets=secrets),
                    user_message=public_user_message(category),
                ).bounded_dump()
            raise MCPCallFailure(failure)
        result = payload.get("result")
        if not isinstance(result, dict):
            raise MCPCallFailure(MCPFailure(
                kind=MCPFailureKind.PROTOCOL,
                category=MCPFailureCategory.UNKNOWN,
                code="missing_result",
                message="MCP tools/call response has no result object",
                details=safe_diagnostic(payload, secrets=_secrets),
                stage="tools_call",
                user_message=public_user_message(MCPFailureCategory.UNKNOWN),
            ).bounded_dump())
        if result.get("isError"):
            meta = result.get("_meta") if isinstance(result.get("_meta"), dict) else {}
            failure = normalize_failure(meta.get("portal.failure"), secrets=_secrets)
            if failure is None:
                content = safe_diagnostic(result.get("content"), secrets=_secrets)
                message = "\n".join(
                    str(item.get("text")) for item in content
                    if isinstance(item, dict) and isinstance(item.get("text"), str)
                ) or "MCP tool reported an error"
                failure = MCPFailure(
                    kind=MCPFailureKind.TOOL,
                    category=MCPFailureCategory.UNKNOWN,
                    code="tool_error",
                    message=message,
                    details=safe_diagnostic(result, secrets=_secrets),
                    user_message=public_user_message(MCPFailureCategory.UNKNOWN),
                ).bounded_dump()
            result["content"] = safe_diagnostic(result.get("content"), secrets=_secrets)
            if "structuredContent" in result:
                result["structuredContent"] = safe_diagnostic(result["structuredContent"], secrets=_secrets)
            result["_meta"] = {**meta, "portal.failure": failure}
        return result


def mcp_result_error_message(result: Dict[str, Any]) -> Optional[str]:
    if not bool(result.get("isError")):
        return None
    meta = result.get("_meta") if isinstance(result.get("_meta"), dict) else {}
    failure = normalize_failure(meta.get("portal.failure"))
    if failure is not None:
        return failure["user_message"]
    # Legacy servers may return arbitrary upstream text in content. Keep this
    # health/user-facing helper safe; callers that need diagnostics consume the
    # normalized `portal.failure` envelope added by mcp_call_tool.
    return public_user_message(MCPFailureCategory.UNKNOWN)
