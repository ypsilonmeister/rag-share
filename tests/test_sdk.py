"""Smoke tests against the installed MCP SDK; no model or Drive credentials."""
import asyncio
import json
import unittest
from unittest.mock import patch

import httpx

import monitor
import server


class SDKTests(unittest.IsolatedAsyncioTestCase):
    async def test_registered_tools_and_argument_schemas(self):
        tools = {tool.name: tool for tool in await server.mcp.list_tools()}
        self.assertEqual(set(tools), {"memory_search", "memory_read"})
        self.assertEqual(tools["memory_search"].input_schema["required"], ["query"])
        self.assertEqual(tools["memory_read"].input_schema["required"], ["file_id"])

    async def test_real_sdk_dispatches_search_and_read(self):
        page = {"fileId": "note", "text": "日本語", "next_offset": None}
        with patch.object(server.INDEX, "search", return_value=[]) as search, \
             patch.object(server.INDEX, "read", return_value=page) as read, \
             patch.object(server, "access_log"):
            result = await server.mcp.call_tool("memory_search", {"query": "日本語"})
            self.assertFalse(result.is_error)
            self.assertEqual(json.loads(result.content[0].text),
                             {"query": "日本語", "hits": []})
            search.assert_called_once_with("日本語", 5)
            result = await server.mcp.call_tool(
                "memory_read", {"file_id": "note", "limit": 3})
            self.assertFalse(result.is_error)
            self.assertEqual(json.loads(result.content[0].text), page)
            read.assert_called_once_with("note", 0, 3)

    async def test_transport_app_and_bearer_gate(self):
        app = server.mcp.streamable_http_app(
            stateless_http=True, json_response=True,
            transport_security=server.TRANSPORT_SECURITY)
        app = server.OAuthRouter(server.BearerAuthMiddleware(app))
        messages = []

        async def receive():
            raise AssertionError("unauthenticated request must not reach the SDK")

        async def send(message):
            messages.append(message)

        with patch.object(server, "verify_any_token", return_value=None), \
             patch.object(server, "access_log"):
            await app({"type": "http", "method": "POST", "path": "/mcp",
                       "headers": []}, receive, send)
        self.assertEqual(messages[0]["status"], 401)
        headers = {key.lower(): value for key, value in messages[0]["headers"]}
        self.assertIn(b"www-authenticate", headers)

    async def test_public_monitor_against_real_sdk_transport(self):
        base = "https://localhost"
        resource = {"resource": base + "/mcp", "authorization_servers": [base]}
        issuer = {"issuer": base, "authorization_endpoint": base + "/authorize",
                  "token_endpoint": base + "/token", "registration_endpoint": base + "/register"}
        challenge = f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource"'
        app = server.OAuthRouter(server.BearerAuthMiddleware(
            server.mcp.streamable_http_app(stateless_http=True, json_response=True,
                                           transport_security=server.TRANSPORT_SECURITY)))
        loop = asyncio.get_running_loop()

        def verify(header):
            return "monitor" if header == "Bearer probe-token" else None

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
            def request(method, url, *, timeout, allow_redirects, **kwargs):
                pending = asyncio.run_coroutine_threadsafe(
                    client.request(method, url, follow_redirects=allow_redirects, **kwargs),
                    loop)
                return pending.result(timeout=timeout)

            with patch.object(server, "PROTECTED_RESOURCE_METADATA", resource), \
                 patch.object(server, "AUTHORIZATION_SERVER_METADATA", issuer), \
                 patch.object(server, "WWW_AUTHENTICATE", challenge), \
                 patch.object(server, "verify_any_token", side_effect=verify), \
                 patch.object(server, "access_log"), \
                 patch.object(server.INDEX, "search", return_value=[{"fileId": "canary"}]), \
                 patch.object(monitor.requests, "Session") as session:
                request_mock = session.return_value.__enter__.return_value.request
                request_mock.side_effect = request
                async with server.mcp.session_manager.run():
                    await asyncio.to_thread(monitor.check_public, base,
                                            "probe-token", "probe", "canary")
