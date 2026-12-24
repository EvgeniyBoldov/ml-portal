from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from app.services.mcp_jsonrpc_client import (
    MCPCallFailure,
    mcp_call_tool,
    mcp_initialize,
    mcp_list_tools,
    mcp_result_error_message,
)


class _Client:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def post(self, *_args, **_kwargs):
        if self.error is not None:
            raise self.error
        return self.response


def _response(payload, status=200):
    body = json.dumps(payload)
    return SimpleNamespace(status_code=status, content=body.encode(), text=body)


@pytest.mark.asyncio
async def test_mcp_client_transport_failure_is_normalized_with_stage():
    with patch("app.services.mcp_jsonrpc_client.httpx.AsyncClient", return_value=_Client(error=httpx.ConnectError("offline"))):
        with pytest.raises(MCPCallFailure) as raised:
            await mcp_call_tool(provider_url="https://mcp.example", session_id="s", tool_name="search")
    failure = raised.value.mcp_failure
    assert failure["kind"] == "transport"
    assert failure["category"] == "availability"
    assert failure["stage"] == "tools_call"


@pytest.mark.asyncio
async def test_mcp_client_jsonrpc_error_preserves_code_and_data():
    response = _response({"jsonrpc": "2.0", "id": 2, "error": {
        "code": -32017, "message": "query parser failed", "data": {"cause": "invalid CQL"},
    }})
    with patch("app.services.mcp_jsonrpc_client.httpx.AsyncClient", return_value=_Client(response=response)):
        with pytest.raises(MCPCallFailure) as raised:
            await mcp_call_tool(provider_url="https://mcp.example", session_id="s", tool_name="search")
    failure = raised.value.mcp_failure
    assert failure["kind"] == "rpc"
    assert failure["rpc_code"] == -32017
    assert failure["rpc_data"] == {"cause": "invalid CQL"}
    assert failure["message"] == "query parser failed"


@pytest.mark.asyncio
async def test_mcp_client_legacy_iserror_is_normalized_and_public_message_is_safe():
    response = _response({"jsonrpc": "2.0", "id": 2, "result": {
        "isError": True, "content": [{"type": "text", "text": "upstream CQL parse failure"}],
        "structuredContent": {"reason": "invalid CQL"},
    }})
    with patch("app.services.mcp_jsonrpc_client.httpx.AsyncClient", return_value=_Client(response=response)):
        result = await mcp_call_tool(provider_url="https://mcp.example", session_id="s", tool_name="search")
    failure = result["_meta"]["portal.failure"]
    assert failure["kind"] == "tool"
    assert failure["message"] == "upstream CQL parse failure"
    assert failure["details"]["structuredContent"]["reason"] == "invalid CQL"
    assert mcp_result_error_message(result) == "The source request failed."


@pytest.mark.asyncio
async def test_mcp_client_non_object_json_response_is_protocol_failure():
    response = SimpleNamespace(status_code=200, content=b"[]", text="[]")
    with patch("app.services.mcp_jsonrpc_client.httpx.AsyncClient", return_value=_Client(response=response)):
        with pytest.raises(MCPCallFailure) as raised:
            await mcp_call_tool(provider_url="https://mcp.example", session_id="s", tool_name="search")
    assert raised.value.mcp_failure["kind"] == "protocol"


@pytest.mark.parametrize("session_id", [None, "stateful-session"])
async def test_discovery_and_admin_calls_use_negotiated_transport(monkeypatch, session_id):
    methods = []
    tools = [{"name": "first"}, {"name": "second"}]

    def handle(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method = payload["method"]
        methods.append(method)
        assert request.headers["Authorization"] == "Bearer test-token"
        if method == "initialize":
            assert "mcp-session-id" not in request.headers
            return httpx.Response(
                200,
                headers={"mcp-session-id": session_id} if session_id else {},
                json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-03-26"}},
            )

        assert request.headers.get("mcp-session-id") == session_id
        assert request.headers["MCP-Protocol-Version"] == "2025-03-26"
        if method == "notifications/initialized":
            assert "id" not in payload
            return httpx.Response(202)
        if method == "tools/list":
            result = (
                {"tools": [tools[1]]} if payload["params"].get("cursor") == "next"
                else {"tools": [tools[0]], "nextCursor": "next"}
            )
        else:
            assert method == "tools/call"
            result = {"structuredContent": {"ok": True}}

        # Notifications and the RPC reply can arrive on the same SSE stream.
        reply = json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": result})
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text='data: {"jsonrpc":"2.0","method":"notifications/message"}\n\n'
                 f"event: message\ndata: {reply}\n\n",
        )

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        "app.services.mcp_jsonrpc_client.httpx.AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(handle), **kwargs),
    )
    url = "https://mcp.example"
    auth = {"Authorization": "Bearer test-token"}
    assert await mcp_list_tools(provider_url=url, auth_headers=auth) == tools
    initialization = await mcp_initialize(provider_url=url, auth_headers=auth)
    result = await mcp_call_tool(
        provider_url=url,
        session_id=initialization.session_id,
        protocol_version=initialization.protocol_version,
        tool_name="first",
        auth_headers=auth,
    )
    assert result["structuredContent"] == {"ok": True}
    assert methods == [
        "initialize", "notifications/initialized", "tools/list", "tools/list",
        "initialize", "notifications/initialized", "tools/call",
    ]


async def test_discovery_stops_on_initialize_rpc_error_without_session(monkeypatch):
    def handle(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["method"] == "initialize"
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32603, "message": "server error"}},
        )

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        "app.services.mcp_jsonrpc_client.httpx.AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(handle), **kwargs),
    )
    with pytest.raises(ValueError, match="MCP initialize failed"):
        await mcp_list_tools(provider_url="https://mcp.example")
