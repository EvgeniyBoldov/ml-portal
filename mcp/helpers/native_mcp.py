"""Shared HTTP transport for MCP tools backed directly by an authenticated API."""
from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request, Response
from pydantic import BaseModel, ConfigDict, ValidationError

from helpers.adapter_policy import INTERNAL_ARGUMENTS
from helpers.mcp_connector import (
    ResolvedCredential, configured_broker_url, configured_tool_policy, resolve_request_credential,
)
from helpers.observability import BrokerHTTPError, log_mcp_event, normalize_request_id
from portal_mcp_contract import MCPFailure, MCPFailureCategory, MCPFailureKind, public_user_message


SESSION_TTL_SECONDS = 3600


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


@dataclass(frozen=True)
class NativeTool:
    input_model: type[ToolInput]
    description: str
    read_only: bool = True

    def descriptor(self, name: str) -> dict[str, Any]:
        return {
            "name": name,
            "description": self.description,
            "inputSchema": {**self.input_model.model_json_schema(), "x-runtime": {"risk_level": "risky"}},
            "annotations": {"readOnlyHint": self.read_only, "destructiveHint": False},
        }


@dataclass
class NativeCall:
    request_id: str
    stage: str = "credential_resolution"



def _rpc_error(rpc_id: Any, code: int, message: str, **extra: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message, **extra}}



def create_native_app(
    service: str,
    tools: dict[str, NativeTool],
    execute: Callable[[ResolvedCredential, str, ToolInput, NativeCall], Awaitable[dict[str, Any]]],
) -> FastAPI:
    catalog = [tool.descriptor(name) for name, tool in tools.items()]
    policy = configured_tool_policy(catalog, allowlist_env=f"{service.upper()}_MCP_ENABLED_TOOLS")
    published_tools = policy.filter_tools(catalog)
    app = FastAPI(title=f"{service} MCP")
    server_name = f"{service.lower()}-mcp"
    logger = logging.getLogger(f"mcp.{service.lower()}")
    sessions: dict[str, float] = {}

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/")
    @app.post("/mcp")
    async def mcp(request: Request, response: Response) -> Any:
        try:
            payload = await request.json()
        except ValueError:
            return _rpc_error(None, -32700, "Parse error")
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            return _rpc_error(None, -32600, "Invalid request")
        rpc_id, method = payload.get("id"), payload.get("method")
        envelope = {"jsonrpc": "2.0", "id": rpc_id}
        now = time.monotonic()
        if method == "initialize":
            for key in [key for key, expiry in sessions.items() if expiry <= now]:
                del sessions[key]
            session = uuid4().hex
            sessions[session] = now + SESSION_TTL_SECONDS
            response.headers["mcp-session-id"] = session
            return {**envelope, "result": {
                "protocolVersion": "2024-11-05", "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": server_name, "version": "1.0.0"},
            }}
        session = request.headers.get("mcp-session-id", "")
        if sessions.get(session, 0) <= now:
            sessions.pop(session, None)
            return _rpc_error(rpc_id, -32002, "Session not initialized")
        if method == "notifications/initialized":
            return Response(status_code=202)
        if method == "ping":
            return {**envelope, "result": {}}
        if method == "tools/list":
            return {**envelope, "result": {"tools": published_tools}}
        if method != "tools/call":
            return _rpc_error(rpc_id, -32601, "Method not found")
        params = payload.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("arguments", {}), dict):
            return _rpc_error(rpc_id, -32602, "Invalid tool arguments")
        name = params.get("name")
        if not isinstance(name, str) or not policy.allows(name):
            return _rpc_error(rpc_id, -32602, "Unknown tool")
        arguments = params.get("arguments", {})
        try:
            args = tools[name].input_model.model_validate({k: v for k, v in arguments.items() if k not in INTERNAL_ARGUMENTS})
        except ValidationError:
            return _rpc_error(rpc_id, -32602, "Arguments do not match the tool schema")

        request_id = normalize_request_id(request.headers.get("x-portal-request-id"))
        call = NativeCall(request_id)
        log_mcp_event(logger, outcome="started", request_id=request_id, server=service.lower(),
                      method=method, tool=name, stage=call.stage)
        try:
            credential = await resolve_request_credential(
                arguments, request_id=request_id, server=service.lower(), tool=name,
                timeout_s=int(os.environ.get("MCP_SECRET_BROKER_TIMEOUT_SECONDS", "10")),
                trusted_broker_url=configured_broker_url(),
            )
            result = await execute(credential, name, args, call)
        except (ValueError, httpx.HTTPError) as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            if isinstance(exc, BrokerHTTPError):
                status = exc.status_code
            category = {
                401: MCPFailureCategory.AUTH, 403: MCPFailureCategory.ACCESS, 429: MCPFailureCategory.RATE_LIMIT,
            }.get(status, MCPFailureCategory.UNKNOWN)
            if (status and status >= 500) or isinstance(exc, httpx.RequestError):
                category = MCPFailureCategory.AVAILABILITY
            log_mcp_event(
                logger, outcome="failed", request_id=request_id, server=service.lower(), method=method,
                tool=name, stage=call.stage, http_status=status, error_type=type(exc).__name__,
            )
            message = f"{service} {call.stage.replace('_', ' ')} failed"
            failure = MCPFailure(
                kind=MCPFailureKind.HTTP if status else (
                    MCPFailureKind.TRANSPORT if isinstance(exc, httpx.RequestError) else MCPFailureKind.PROTOCOL
                ),
                category=category, message=message, stage=call.stage, request_id=request_id,
                http_status=status, user_message=public_user_message(category),
            ).bounded_dump()
            return _rpc_error(rpc_id, -32000, message, data=failure)

        log_mcp_event(logger, outcome="completed", request_id=request_id, server=service.lower(),
                      method=method, tool=name, stage=call.stage)
        return {**envelope, "result": {
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
            "structuredContent": result,
        }}

    return app
