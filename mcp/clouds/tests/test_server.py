from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from fastapi import Response


MCP_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(MCP_ROOT))

from clouds import server  # noqa: E402


class CloudsServerTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        server.SESSIONS.add("test-session")

    async def asyncTearDown(self) -> None:
        server.SESSIONS.discard("test-session")

    async def _call(self, name: str, arguments: dict) -> dict:
        request = SimpleNamespace(json=AsyncMock(return_value={
            "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments},
        }))
        with patch.object(server, "_resolve_runtime_access", new=AsyncMock(
            return_value=("https://clouds.example", {"X-API-Key": "secret"}),
        )):
            return await server.mcp_root(request, Response(), mcp_session_id="test-session")

    def test_base_url_strips_api_prefix_and_rejects_userinfo(self) -> None:
        self.assertEqual(server._normalize_base_url("https://clouds.example/gateway/api/v1/"),
                         "https://clouds.example/gateway")
        with self.assertRaises(ValueError):
            server._normalize_base_url("https://user:pass@clouds.example")

    def test_data_source_url_is_not_taken_from_tool_arguments(self) -> None:
        with self.assertRaisesRegex(ValueError, "data connector"):
            server._extract_base_url({}, {"base_url": "https://attacker.example"})

    async def test_runtime_auth_uses_only_the_clouds_api_key_scheme(self) -> None:
        credential = SimpleNamespace(
            payload={"api_key": "private-key"}, auth_type="api_key", instance_id="data-instance",
            credential_id="credential-id",
        )
        with patch.object(server, "resolve_request_credential", new=AsyncMock(return_value=credential)):
            base, headers = await server._resolve_runtime_access(
                {"instance_context": {"data_instance_url": "https://clouds.example/api/v1"}},
                request_id="request-1", tool_name="clouds_search_user",
            )
        self.assertEqual(base, "https://clouds.example")
        self.assertEqual(headers, {"X-API-Key": "private-key"})

        credential.auth_type = "bearer"
        credential.payload = {"access_token": "private-key"}
        with patch.object(server, "resolve_request_credential", new=AsyncMock(return_value=credential)):
            with self.assertRaisesRegex(ValueError, "requires an api_key"):
                await server._resolve_runtime_access(
                    {"instance_context": {"data_instance_url": "https://clouds.example"}},
                    request_id="request-1", tool_name="clouds_search_user",
                )

    def test_send_body_requires_exactly_one_selector(self) -> None:
        with self.assertRaisesRegex(ValueError, "exactly one"):
            server._send_message_body({"text": "hello"})
        with self.assertRaisesRegex(ValueError, "exactly one"):
            server._send_message_body({"text": "hello", "chat_id": "a", "email": "b@example.org"})

    def test_direct_is_only_valid_for_assignment_recipient(self) -> None:
        with self.assertRaisesRegex(ValueError, "only with run_id"):
            server._send_message_body({"text": "hello", "chat_id": "chat-1", "direct": True})
        self.assertEqual(server._send_message_body({"text": "hello", "run_id": "run-1", "direct": True}),
                         {"run_id": "run-1", "text": "hello", "direct": True})

    async def test_search_user_uses_email_or_ad_pair(self) -> None:
        with patch.object(server, "_clouds_request", new=AsyncMock(return_value={"user": None})) as call:
            result = await self._call("clouds_search_user", {"email": "a@example.org", "bot_id": "bot-1"})
        self.assertFalse(result["result"]["isError"])
        self.assertEqual(call.await_args.kwargs["path"], "/api/v1/users/search")
        self.assertEqual(call.await_args.kwargs["body"], {"email": "a@example.org", "bot_id": "bot-1"})

        with patch.object(server, "_clouds_request", new=AsyncMock(return_value={"user": None})) as call:
            await self._call("clouds_search_user", {"ad_login": "jdoe", "ad_domain": "example.org"})
        self.assertEqual(call.await_args.kwargs["body"], {"ad_login": "jdoe", "ad_domain": "example.org"})

        invalid = await self._call("clouds_search_user", {
            "email": "a@example.org", "ad_login": "jdoe", "ad_domain": "example.org",
        })
        self.assertTrue(invalid["result"]["isError"])

    async def test_chat_history_uses_assignment_run_id_and_bounded_limit(self) -> None:
        with patch.object(server, "_clouds_request", new=AsyncMock(return_value={"messages": []})) as call:
            result = await self._call("clouds_get_chat_messages", {
                "chat_id": "chat/1", "run_id": "run-1", "limit": 500,
            })
        self.assertFalse(result["result"]["isError"])
        self.assertEqual(call.await_args.kwargs["path"], "/api/v1/chats/chat%2F1/messages")
        self.assertEqual(call.await_args.kwargs["params"], {"run_id": "run-1", "limit": 500})

        invalid = await self._call("clouds_get_chat_messages", {
            "chat_id": "chat-1", "run_id": "run-1", "limit": 501,
        })
        self.assertTrue(invalid["result"]["isError"])

    async def test_send_message_and_notification_use_distinct_routes(self) -> None:
        for tool, path in (
            ("clouds_send_message", "/api/v1/messages"),
            ("clouds_send_notification", "/api/v1/notifications"),
        ):
            with patch.object(server, "_clouds_request", new=AsyncMock(return_value={"job_id": 7, "status": "pending"})) as call:
                result = await self._call(tool, {"run_id": "run-1", "text": "hello", "direct": True})
            self.assertFalse(result["result"]["isError"])
            self.assertEqual(call.await_args.kwargs["path"], path)
            self.assertEqual(call.await_args.kwargs["body"], {"run_id": "run-1", "text": "hello", "direct": True})

    async def test_tool_list_marks_external_writes_risky(self) -> None:
        request = SimpleNamespace(json=AsyncMock(return_value={"id": 1, "method": "tools/list"}))
        response = await server.mcp_root(request, Response(), mcp_session_id="test-session")
        risks = {item["name"]: item["inputSchema"]["x-runtime"]["risk_level"]
                 for item in response["result"]["tools"]}
        self.assertEqual(risks["clouds_search_user"], "safe")
        self.assertEqual(risks["clouds_get_chat_messages"], "safe")
        self.assertEqual(risks["clouds_send_message"], "risky")
        self.assertEqual(risks["clouds_send_notification"], "risky")


if __name__ == "__main__":
    import unittest

    unittest.main()
