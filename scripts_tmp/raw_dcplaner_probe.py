"""Raw dcplaner MCP probe: compare search_job_cards responses for different filters."""
import asyncio
import json

import httpx

URL = "http://192.168.220.128:8005/api/v1/mcp"
BEARER = "0skWJJ5dTBcxxONQ05jb3XN_yZo5BsNiCYWd5yoOUGY"
ACTION_TOKEN = "e2e-test-action-token-001"


def _parse_sse(text: str):
    for line in text.splitlines():
        if line.startswith("data:"):
            try:
                return json.loads(line[5:].strip())
            except ValueError:
                continue
    return None


async def main() -> None:
    headers = {
        "Authorization": f"Bearer {BEARER}",
        "X-Action-Token": ACTION_TOKEN,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    async with httpx.AsyncClient(timeout=30) as client:
        # initialize
        r = await client.post(URL, headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "raw-probe", "version": "0.1"},
            },
        })
        session_id = r.headers.get("mcp-session-id", "")
        print(f"initialize: status={r.status_code} session={session_id[:12]}...")
        headers["mcp-session-id"] = session_id
        await client.post(URL, headers=headers, json={
            "jsonrpc": "2.0", "method": "notifications/initialized",
        })

        for label, arguments in [
            ("filters={}", {"filters": {}}),
            ("filters={limit:10}", {"filters": {"limit": 10}}),
            ("filters={query:'а'}", {"filters": {"query": "а", "limit": 5}}),
        ]:
            r = await client.post(URL, headers=headers, json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "search_job_cards", "arguments": arguments},
            })
            data = _parse_sse(r.text)
            result = (data or {}).get("result", {})
            content = result.get("content", [])
            text = content[0].get("text", "") if content else ""
            print(f"\nsearch_job_cards {label}: status={r.status_code} isError={result.get('isError')}")
            print(f"  text[:600]={text[:600]}")


if __name__ == "__main__":
    asyncio.run(main())