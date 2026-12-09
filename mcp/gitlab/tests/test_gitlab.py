import json

import httpx
import pytest

from gitlab.server import TOOLS, execute_tool
from helpers.mcp_connector import configured_broker_url
from helpers.native_mcp import create_native_app


@pytest.mark.asyncio
async def test_gitlab_mcp_binds_read_tools_to_portal_credentials(monkeypatch):
    monkeypatch.setenv("GITLAB_MCP_ENABLED_TOOLS", ",".join(TOOLS))
    app = create_native_app("GitLab", TOOLS, execute_tool)
    ipath = "/gitlab/api/v4/projects/team%2Fapp"
    source = "https://gitlab.example.com/gitlab/api/v4/"
    calls = []
    routes = {
        "/gitlab/api/v4/projects": ("search=portal&page=1", [{"id": 2, "runners_token": "private-runner-token"}]),
        ipath: ("", {"id": 2, "default_branch": "main"}),
        f"{ipath}/issues": ("state=opened", [{"iid": 4}]),
        f"{ipath}/issues/4": ("", {"iid": 4}),
        f"{ipath}/merge_requests": ("state=merged", [{"iid": 5}]),
        f"{ipath}/merge_requests/5": ("", {"iid": 5}),
        f"{ipath}/pipelines": ("ref=release%2Fnext", [{"id": 42, "status": "success"}]),
        f"{ipath}/pipelines/42": ("", {"id": 42, "status": "success"}),
        f"{ipath}/repository/files/docs%2Fguide.md/raw": ("ref=feature%2Fdocs", b"hello"),
    }

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if str(request.url) == configured_broker_url():
            assert request.method == "POST"
            assert request.headers["Authorization"] == "Bearer portal-reference"
            assert not request.content
            return httpx.Response(200, json={
                "auth_type": "token", "source_url": source, "instance_id": "gitlab-data",
                "payload": {"token": "gitlab-private-token"},
            })
        assert request.url.host == "gitlab.example.com"
        assert request.method == "GET"
        assert request.headers["PRIVATE-TOKEN"] == "gitlab-private-token"
        assert request.headers["x-portal-request-id"] == "gitlab-smoke"
        assert "Authorization" not in request.headers
        path = request.url.raw_path.partition(b"?")[0].decode()
        if path == "/gitlab/api/v4/projects/999":
            return httpx.Response(302, headers={"Location": "https://untrusted.example/"})
        if path == "/gitlab/api/v4/projects/403":
            return httpx.Response(403, text="secret upstream error")
        if path == f"{ipath}/repository/files/large.md/raw":
            return httpx.Response(200, content=b"x" * (256 * 1024 + 1))
        if path == f"{ipath}/repository/files/README.md/raw":
            assert not request.url.params
            return httpx.Response(200, content=b"default branch")
        query, result = routes[path]
        expected_query = httpx.QueryParams(query)
        assert all(request.url.params[key] == value for key, value in expected_query.items())
        if isinstance(result, bytes):
            return httpx.Response(200, content=result)
        headers = {}
        if path.endswith("/projects"):
            headers["Link"] = '<https://untrusted.example/?page=2>; rel="next"'
        if path.endswith("/issues"):
            headers["X-Next-Page"] = "3"
        return httpx.Response(200, json=result, headers=headers)

    original_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(
        transport=httpx.MockTransport(upstream), **kwargs,
    ))
    async with original_client(transport=httpx.ASGITransport(app=app), base_url="http://gitlab-mcp") as client:
        async def rpc(method, params=None):
            return await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

        initialized = await rpc("initialize")
        client.headers["mcp-session-id"] = initialized.headers["mcp-session-id"]
        client.headers["x-portal-request-id"] = "gitlab-smoke"
        listed = (await rpc("tools/list")).json()["result"]["tools"]
        assert len(listed) == 9
        assert all(tool["annotations"]["readOnlyHint"] and tool["inputSchema"]["x-runtime"]["risk_level"] == "risky" for tool in listed)
        assert not calls

        async def tool(name, *, broker_url=None, **args):
            args["instance_context"] = {
                "data_instance_url": "https://untrusted.example/",
                "credential_access": {
                    "resolve_url": broker_url or configured_broker_url(), "token": "portal-reference",
                },
            }
            response = (await rpc("tools/call", {"name": f"gitlab_{name}", "arguments": args})).json()
            assert "gitlab-private-token" not in json.dumps(response)
            return response

        assert "error" in await tool("list_projects", broker_url="https://untrusted.example/resolve")
        assert "error" in await tool("get_issue", project="team/../other", iid=4)
        assert "error" in await tool("get_project", project="team/app", url="https://untrusted.example/")
        assert "error" in await tool("get_file", project="team/app", file_path="../secret")
        assert not calls

        cases = [
            ("list_projects", {"search": "portal"}, {"items": [{"id": 2}], "next_page": 2}),
            ("get_project", {}, {"id": 2, "default_branch": "main"}),
            ("list_issues", {"state": "opened"}, {"items": [{"iid": 4}], "next_page": 3}),
            ("get_issue", {"iid": 4}, {"iid": 4}),
            ("list_merge_requests", {"state": "merged"}, {"items": [{"iid": 5}], "next_page": None}),
            ("get_merge_request", {"iid": 5}, {"iid": 5}),
            ("list_pipelines", {"ref": "release/next"}, {"items": [{"id": 42, "status": "success"}], "next_page": None}),
            ("get_pipeline", {"pipeline_id": 42}, {"id": 42, "status": "success"}),
            ("get_file", {"file_path": "docs/guide.md", "ref": "feature/docs"},
             {"file_path": "docs/guide.md", "ref": "feature/docs", "content": "hello"}),
            ("get_file", {"file_path": "README.md"}, {"file_path": "README.md", "ref": "HEAD", "content": "default branch"}),
        ]
        for name, arguments, expected in cases:
            if name != "list_projects":
                arguments = {"project": "team/app", **arguments}
            response = await tool(name, **arguments)
            assert response["result"]["structuredContent"] == expected
        assert len(calls) == len(cases) * 2

        redirect = await tool("get_project", project=999)
        assert redirect["error"]["data"]["http_status"] == 302
        assert len(calls) == len(cases) * 2 + 2
        denied = await tool("get_project", project=403)
        assert denied["error"]["data"]["category"] == "access"
        assert "secret upstream error" not in json.dumps(denied)
        too_large = await tool("get_file", project="team/app", file_path="large.md")
        assert too_large["error"]["data"]["stage"] == "gitlab_request"
