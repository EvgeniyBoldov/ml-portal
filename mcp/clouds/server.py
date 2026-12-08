from __future__ import annotations

import json
import logging
import os
import uuid
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, Response

from helpers.adapter_auth import AuthProfile, upstream_auth_headers
from helpers.mcp_connector import resolve_request_credential
from helpers.observability import log_mcp_event, normalize_request_id, safe_error_detail, safe_target


app = FastAPI(title="Clouds MCP Shim", version="1.0.0")
logger = logging.getLogger("mcp.clouds")

VERIFY_SSL = os.environ.get("CLOUDS_VERIFY_SSL", "true").lower() == "true"
CLOUDS_CA_BUNDLE = (os.environ.get("CLOUDS_CA_BUNDLE") or "").strip()
REQUEST_TIMEOUT_SECONDS = float(os.environ.get("CLOUDS_TIMEOUT_SECONDS", "30"))
BROKER_TIMEOUT_SECONDS = int(os.environ.get("MCP_SECRET_BROKER_TIMEOUT_SECONDS", "10"))
PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "clouds-mcp-shim", "version": "1.0.0"}
SESSIONS: set[str] = set()


def _jsonrpc_ok(rpc_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}


def _jsonrpc_err(rpc_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}


def _normalize_base_url(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("Clouds API base URL is not configured on the data connector")
    parsed = urlsplit(raw)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment):
        raise ValueError("Clouds API URL must be an http(s) base URL without credentials, query, or fragment")
    path = parsed.path.rstrip("/")
    if path.endswith("/api/v1"):
        path = path[:-7]
    elif path.endswith("/api"):
        path = path[:-4]
    return urlunsplit((parsed.scheme, parsed.netloc, path.rstrip("/"), "", "")).rstrip("/")


def _extract_base_url(payload: dict[str, Any], arguments: dict[str, Any]) -> str:
    context = arguments.get("instance_context")
    context = context if isinstance(context, dict) else {}
    config = context.get("config")
    config = config if isinstance(config, dict) else {}
    for source, keys in (
        (context, ("data_instance_url", "provider_url", "base_url")),
        (config, ("clouds_url", "base_url", "url")),
        (payload, ("clouds_url", "base_url", "url")),
    ):
        for key in keys:
            candidate = source.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return _normalize_base_url(candidate)
    raise ValueError("Configure the Clouds Gateway API URL on the data connector")


async def _resolve_runtime_access(
    arguments: dict[str, Any], *, request_id: str = "", tool_name: str = "",
) -> tuple[str, dict[str, str]]:
    credential = await resolve_request_credential(
        arguments,
        timeout_s=BROKER_TIMEOUT_SECONDS,
        allow_raw=os.environ.get("MCP_ADAPTER_ALLOW_RAW_CREDENTIALS", "false").lower() == "true",
        request_id=request_id,
        server="clouds",
        tool=tool_name,
    )
    base_url = _extract_base_url(credential.payload, arguments)
    headers = upstream_auth_headers(
        credential,
        profile=AuthProfile(api_key_header="X-API-Key"),
        tool_name=tool_name,
        target_url=base_url,
    )
    if "X-API-Key" not in headers:
        raise ValueError("Clouds API requires an api_key credential delivered as X-API-Key")
    context = arguments.get("instance_context")
    context = context if isinstance(context, dict) else {}
    log_mcp_event(
        logger,
        outcome="completed",
        request_id=request_id,
        server="clouds",
        method="tools/call",
        tool=tool_name,
        stage="upstream_authentication",
        target=safe_target(base_url),
        data_instance_id=str(context.get("data_instance_id") or credential.instance_id),
        provider_instance_id=str(context.get("provider_instance_id") or ""),
        credential_id=credential.credential_id,
        auth_type=credential.auth_type,
        auth_headers=",".join(sorted(headers)),
    )
    return base_url, headers


async def _clouds_request(
    *, base_url: str, headers: dict[str, str], method: str, path: str,
    request_id: str, tool_name: str, params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
) -> Any:
    url = f"{base_url}{path}"
    verify: bool | str = CLOUDS_CA_BUNDLE if CLOUDS_CA_BUNDLE else VERIFY_SSL
    log_mcp_event(
        logger, outcome="started", request_id=request_id, server="clouds",
        method=method, tool=tool_name, stage="clouds_api_request",
        target=safe_target(url), target_path=path,
    )
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS, verify=verify) as client:
        response = await client.request(method, url, headers={**headers, "Accept": "application/json"},
                                        params=params, json=body)
    if response.is_error or response.is_redirect:
        log_mcp_event(
            logger, outcome="failed", request_id=request_id, server="clouds",
            method=method, tool=tool_name, stage="clouds_api_response",
            target=safe_target(url), target_path=path, http_status=response.status_code,
            error_type="CloudsHTTPError",
        )
        if response.is_redirect:
            raise httpx.HTTPStatusError("Clouds API redirect was not followed", request=response.request, response=response)
        response.raise_for_status()
    log_mcp_event(
        logger, outcome="completed", request_id=request_id, server="clouds",
        method=method, tool=tool_name, stage="clouds_api_response",
        target=safe_target(url), target_path=path, http_status=response.status_code,
        response_bytes=len(response.content),
    )
    if not response.content:
        return {"status_code": response.status_code}
    try:
        return response.json()
    except ValueError as exc:
        raise ValueError("Clouds API returned a non-JSON response") from exc


def _tool_result(data: Any, *, is_error: bool = False) -> dict[str, Any]:
    structured = data if isinstance(data, (dict, list)) else {"value": data}
    return {
        "content": [{"type": "text", "text": json.dumps(structured, ensure_ascii=False, indent=2)}],
        "structuredContent": structured,
        "isError": is_error,
    }


def _required_text(arguments: dict[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} is required")
    return value.strip()


def _optional_bot_id(arguments: dict[str, Any]) -> str | None:
    value = arguments.get("bot_id")
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("bot_id must be a non-empty string when provided")
    return value.strip()


def _send_message_body(arguments: dict[str, Any]) -> dict[str, Any]:
    selectors = ("chat_id", "run_id", "user_huid", "email")
    selected = [key for key in selectors if arguments.get(key) is not None and arguments.get(key) != ""]
    if len(selected) != 1:
        raise ValueError("Specify exactly one recipient selector: chat_id, run_id, user_huid, or email")
    body: dict[str, Any] = {selected[0]: _required_text(arguments, selected[0]), "text": _required_text(arguments, "text")}
    bot_id = _optional_bot_id(arguments)
    if bot_id:
        body["bot_id"] = bot_id
    direct = arguments.get("direct", False)
    if not isinstance(direct, bool):
        raise ValueError("direct must be a JSON boolean")
    if direct:
        if selected[0] != "run_id":
            raise ValueError("direct=true is supported only with run_id")
        body["direct"] = True
    return body


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/")
async def mcp_root(
    request: Request,
    response: Response,
    mcp_session_id: str | None = Header(default=None),
    x_portal_request_id: str | None = Header(default=None),
) -> dict[str, Any]:
    request_id = normalize_request_id(x_portal_request_id)
    payload = await request.json()
    rpc_id = payload.get("id")
    method = payload.get("method")
    params = payload.get("params") or {}
    tool_name = ""
    stage = "request_dispatch"
    try:
        if method == "initialize":
            session_id = str(uuid.uuid4())
            SESSIONS.add(session_id)
            response.headers["mcp-session-id"] = session_id
            return _jsonrpc_ok(rpc_id, {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
                "instructions": "Clouds Gateway MCP shim; messages sent through this server are external side effects.",
            })
        if not mcp_session_id or mcp_session_id not in SESSIONS:
            return _jsonrpc_err(rpc_id, -32002, "Session not initialized")
        if method == "tools/list":
            return _jsonrpc_ok(rpc_id, {"tools": [
                {
                    "name": "clouds_search_user",
                    "description": "Find a BotX user by email or Active Directory login and domain.",
                    "inputSchema": {
                        "type": "object", "x-runtime": {"risk_level": "safe"},
                        "properties": {
                            "email": {"type": "string", "description": "Email address to search."},
                            "ad_login": {"type": "string", "description": "Active Directory login; requires ad_domain."},
                            "ad_domain": {"type": "string", "description": "Active Directory domain; requires ad_login."},
                            "bot_id": {"type": "string", "description": "Optional BotX connection ID when the API key is not route-scoped."},
                        },
                        "oneOf": [{"required": ["email"]}, {"required": ["ad_login", "ad_domain"]}],
                    },
                    "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
                },
                {
                    "name": "clouds_get_chat_messages",
                    "description": "Read messages already stored by Clouds for a source chat attached to an assignment.",
                    "inputSchema": {
                        "type": "object", "x-runtime": {"risk_level": "safe"},
                        "properties": {
                            "chat_id": {"type": "string", "minLength": 1},
                            "run_id": {"type": "string", "minLength": 1, "description": "Active assignment UUID; required by the Clouds API."},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
                        }, "required": ["chat_id", "run_id"],
                    },
                    "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
                },
                {
                    "name": "clouds_send_message",
                    "description": "Send a message through Clouds to exactly one chat, assignment, HUID, or email recipient.",
                    "inputSchema": {
                        "type": "object", "x-runtime": {"risk_level": "risky"},
                        "properties": {
                            "chat_id": {"type": "string"}, "run_id": {"type": "string"},
                            "user_huid": {"type": "string"}, "email": {"type": "string"},
                            "text": {"type": "string", "minLength": 1},
                            "bot_id": {"type": "string"},
                            "direct": {"type": "boolean", "default": False, "description": "With run_id, send privately to the assignment author."},
                        }, "required": ["text"],
                        "anyOf": [{"required": [key]} for key in ("chat_id", "run_id", "user_huid", "email")],
                    },
                    "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
                },
                {
                    "name": "clouds_send_notification",
                    "description": "Queue a notification through Clouds to exactly one chat, assignment, HUID, or email recipient.",
                    "inputSchema": {
                        "type": "object", "x-runtime": {"risk_level": "risky"},
                        "properties": {
                            "chat_id": {"type": "string"}, "run_id": {"type": "string"},
                            "user_huid": {"type": "string"}, "email": {"type": "string"},
                            "text": {"type": "string", "minLength": 1},
                            "bot_id": {"type": "string"},
                            "direct": {"type": "boolean", "default": False, "description": "With run_id, notify the assignment author privately."},
                        }, "required": ["text"],
                        "anyOf": [{"required": [key]} for key in ("chat_id", "run_id", "user_huid", "email")],
                    },
                    "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
                },
            ]})
        if method != "tools/call":
            return _jsonrpc_err(rpc_id, -32601, f"Method '{method}' not found")

        tool_name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise ValueError("arguments must be an object")
        context = arguments.get("instance_context")
        context = context if isinstance(context, dict) else {}
        log_mcp_event(
            logger, outcome="started", request_id=request_id, server="clouds",
            method="tools/call", tool=tool_name, stage="tool_call_received",
            data_instance_id=str(context.get("data_instance_id") or ""),
            provider_instance_id=str(context.get("provider_instance_id") or ""),
        )
        stage = "credential_resolution"
        base_url, headers = await _resolve_runtime_access(arguments, request_id=request_id, tool_name=tool_name)
        stage = "tool_execution"

        if tool_name == "clouds_search_user":
            email = arguments.get("email")
            ad_login = arguments.get("ad_login")
            ad_domain = arguments.get("ad_domain")
            has_email = isinstance(email, str) and bool(email.strip())
            has_ad = isinstance(ad_login, str) and bool(ad_login.strip()) and isinstance(ad_domain, str) and bool(ad_domain.strip())
            has_any_ad = ad_login is not None or ad_domain is not None
            if has_email and has_any_ad:
                raise ValueError("Provide email or the Active Directory login/domain pair, not both")
            if has_email == has_ad:
                raise ValueError("Provide either email or both ad_login and ad_domain")
            if has_any_ad and not has_ad:
                raise ValueError("ad_login and ad_domain must be provided together")
            body = {"email": email.strip()} if has_email else {"ad_login": ad_login.strip(), "ad_domain": ad_domain.strip()}
            bot_id = _optional_bot_id(arguments)
            if bot_id:
                body["bot_id"] = bot_id
            result = await _clouds_request(
                base_url=base_url, headers=headers, method="POST", path="/api/v1/users/search",
                request_id=request_id, tool_name=tool_name, body=body,
            )
            return _jsonrpc_ok(rpc_id, _tool_result(result))

        if tool_name == "clouds_get_chat_messages":
            chat_id = _required_text(arguments, "chat_id")
            run_id = _required_text(arguments, "run_id")
            limit = arguments.get("limit", 50)
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
                raise ValueError("limit must be an integer from 1 to 500")
            result = await _clouds_request(
                base_url=base_url, headers=headers, method="GET",
                path=f"/api/v1/chats/{quote(chat_id, safe='')}/messages",
                request_id=request_id, tool_name=tool_name,
                params={"run_id": run_id, "limit": limit},
            )
            return _jsonrpc_ok(rpc_id, _tool_result(result))

        if tool_name in {"clouds_send_message", "clouds_send_notification"}:
            body = _send_message_body(arguments)
            path = "/api/v1/messages" if tool_name == "clouds_send_message" else "/api/v1/notifications"
            result = await _clouds_request(
                base_url=base_url, headers=headers, method="POST", path=path,
                request_id=request_id, tool_name=tool_name, body=body,
            )
            return _jsonrpc_ok(rpc_id, _tool_result(result))

        return _jsonrpc_err(rpc_id, -32005, f"Tool '{tool_name}' not found")
    except ValueError as exc:
        log_mcp_event(
            logger, outcome="failed", request_id=request_id, server="clouds",
            method=str(method), tool=tool_name, stage=stage,
            error_type=type(exc).__name__, error_detail=safe_error_detail(exc), rpc_code=-32000,
        )
        return _jsonrpc_ok(rpc_id, _tool_result({"error": str(exc)}, is_error=True))
    except httpx.HTTPStatusError as exc:
        log_mcp_event(
            logger, outcome="failed", request_id=request_id, server="clouds",
            method=str(method), tool=tool_name, stage=stage,
            target=safe_target(str(exc.request.url)), target_path=exc.request.url.path,
            http_status=exc.response.status_code, error_type=type(exc).__name__, rpc_code=-32000,
        )
        return _jsonrpc_ok(rpc_id, _tool_result({
            "error": f"Clouds HTTP {exc.response.status_code}; request failed, not an empty result",
            "status_code": exc.response.status_code,
            "path": exc.request.url.path,
        }, is_error=True))
    except httpx.RequestError as exc:
        log_mcp_event(
            logger, outcome="failed", request_id=request_id, server="clouds",
            method=str(method), tool=tool_name, stage=stage,
            error_type=type(exc).__name__, error_detail=safe_error_detail(exc), rpc_code=-32000,
        )
        return _jsonrpc_ok(rpc_id, _tool_result({"error": f"Clouds request failed ({type(exc).__name__})"}, is_error=True))
    except Exception as exc:
        log_mcp_event(
            logger, outcome="failed", request_id=request_id, server="clouds",
            method=str(method), tool=tool_name, stage=stage,
            error_type=type(exc).__name__, error_detail=safe_error_detail(exc), rpc_code=-32603,
        )
        raise HTTPException(status_code=500, detail="Clouds MCP request failed") from exc
