import json
from urllib.parse import parse_qs

import httpx
import pytest

from helpers.mcp_connector import configured_broker_url
from helpers.native_mcp import create_native_app
from outlook.server import TOOLS, execute_tool


@pytest.mark.asyncio
async def test_outlook_mcp_discovery_and_broker_bound_calls(monkeypatch):
    monkeypatch.setenv("OUTLOOK_MCP_ENABLED_TOOLS", ",".join(TOOLS))
    app = create_native_app("Outlook", TOOLS, execute_tool)
    calls = []
    mailbox = "https://graph.microsoft.com/v1.0/users/support@example.com"
    next_url = f"{mailbox}/mailFolders/inbox/messages?$skip=20"
    tenant = "9ae120af-402a-4fc3-a113-e1251bc689e4"
    send_status = 202
    monkeypatch.setenv("OUTLOOK_TENANT_ID", tenant)

    def upstream(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append((request.method, url))
        if url == configured_broker_url():
            assert not request.content
            assert request.headers["Authorization"] == "Bearer portal-reference"
            assert request.headers["x-portal-request-id"] == "outlook-test"
            return httpx.Response(200, json={
                "auth_type": "oauth", "source_url": mailbox,
                "credential_id": "cred", "instance_id": "source",
                "payload": {"client_id": "app-id", "client_secret": "app-secret"},
            })
        if request.url.host == "login.microsoftonline.com":
            assert request.url.path == f"/{tenant}/oauth2/v2.0/token"
            assert parse_qs(request.content.decode()) == {
                "client_id": ["app-id"], "client_secret": ["app-secret"],
                "grant_type": ["client_credentials"], "scope": ["https://graph.microsoft.com/.default"],
            }
            return httpx.Response(200, json={"access_token": "outlook-token"})
        assert url.startswith(mailbox + "/")
        assert request.headers["Authorization"] == "Bearer outlook-token"
        if request.method == "POST":
            assert url == f"{mailbox}/sendMail"
            assert json.loads(request.content)["message"] == {
                "subject": "Subject",
                "body": {"contentType": "Text", "content": "Body"},
                "toRecipients": [{"emailAddress": {"address": "user@example.com"}}],
            }
            return httpx.Response(send_status, text="private upstream detail" if send_status != 202 else "")
        if "/mailFolders/" in request.url.path:
            if url == next_url:
                return httpx.Response(200, json={"value": []})
            assert request.url.params["$top"] == "20"
            return httpx.Response(200, json={"value": [{"id": "a+/="}], "@odata.nextLink": next_url})
        assert "/messages/a%2B%2F%3D?" in url
        assert request.headers["Prefer"] == 'outlook.body-content-type="text"'
        return httpx.Response(200, json={"body": {"contentType": "text", "content": "Inbox message"}})

    async_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
        transport=httpx.MockTransport(upstream), **kwargs,
    ))
    async with async_client(transport=httpx.ASGITransport(app=app), base_url="http://outlook-mcp") as client:
        async def rpc(method, params=None):
            return await client.post("/mcp", json={
                "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
            })

        initialized = await rpc("initialize")
        client.headers["mcp-session-id"] = initialized.headers["mcp-session-id"]
        client.headers["x-portal-request-id"] = "outlook-test"
        listed = await rpc("tools/list")
        tools = listed.json()["result"]["tools"]
        assert {tool["name"] for tool in tools} == {
            "outlook_list_messages", "outlook_get_message", "outlook_send_mail",
        }
        assert not calls

        async def tool(name, *, broker_url=None, **arguments):
            arguments["instance_context"] = {
                "data_instance_url": "https://untrusted.example",
                "credential_access": {
                    "resolve_url": broker_url or configured_broker_url(), "token": "portal-reference",
                },
            }
            response = await rpc("tools/call", {"name": f"outlook_{name}", "arguments": arguments})
            assert "app-secret" not in response.text
            return response.json()

        rejected = await tool("list_messages", broker_url="https://untrusted.example/resolve")
        assert rejected["error"]["data"]["stage"] == "credential_resolution"
        assert not calls

        page = (await tool("list_messages"))["result"]["structuredContent"]
        assert page["messages"] == [{"id": "a+/="}]
        cursor = page["next_cursor"]
        assert (await tool("list_messages", cursor=cursor))["result"]["structuredContent"]["messages"] == []
        message = await tool("get_message", message_id="a+/=")
        assert message["result"]["structuredContent"]["body"]["content"] == "Inbox message"
        sent = await tool("send_mail", to=["user@example.com"], subject="Subject", body="Body")
        assert sent["result"]["structuredContent"] == {"accepted": True}
        assert calls.count(("POST", configured_broker_url())) == 4
        assert calls.count(("POST", f"{mailbox}/sendMail")) == 1

        tampered = await tool("list_messages", cursor=cursor + "&$expand=attachments")
        assert tampered["error"]["data"]["stage"] == "graph_request"
        assert len([url for _, url in calls if url.startswith(mailbox)]) == 4

        send_status = 429
        declined = await tool("send_mail", to=["user@example.com"], subject="Subject", body="Body")
        assert declined["error"]["data"]["category"] == "rate_limit"
        assert "private upstream detail" not in json.dumps(declined)
        assert calls.count(("POST", f"{mailbox}/sendMail")) == 2
