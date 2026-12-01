from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

import monitor


class FreshnessTests(unittest.TestCase):
    def test_missing_stale_future_and_changed_manifest(self):
        with tempfile.TemporaryDirectory() as path:
            corpus = Path(path)
            with self.assertRaises(FileNotFoundError):
                monitor.check_freshness(corpus, 90)
            manifest = corpus / "manifest.json"
            manifest.write_bytes(b"{}")
            marker = corpus / "last-success.json"
            now = datetime.now(timezone.utc)
            for minutes, error in ((-91, "stale"), (1, "future"), (0, None)):
                with self.subTest(minutes=minutes):
                    marker.write_text(json.dumps({
                        "completed_at": (now + timedelta(minutes=minutes)).isoformat(),
                        "manifest_sha256": hashlib.sha256(b"{}").hexdigest(),
                    }))
                    if error:
                        with self.assertRaisesRegex(ValueError, error):
                            monitor.check_freshness(corpus, 90)
                    else:
                        monitor.check_freshness(corpus, 90)
            manifest.write_bytes(b'{"different": {}}')
            with self.assertRaisesRegex(ValueError, "manifest differs"):
                monitor.check_freshness(corpus, 90)


class PublicTests(unittest.TestCase):
    base = "https://rag.example"
    resource = "/.well-known/oauth-protected-resource"

    def setUp(self):
        self.metadata = {"resource": self.base + "/mcp",
                         "authorization_servers": [self.base]}
        self.issuer = {"issuer": self.base, "authorization_endpoint": self.base + "/authorize",
                       "token_endpoint": self.base + "/token",
                       "registration_endpoint": self.base + "/register"}
        self.payload = {"jsonrpc": "2.0", "id": 2, "result": {
            "content": [{"text": json.dumps({"query": "probe", "hits": [{"fileId": "note"}]})}],
            "isError": False}}
        self.challenge = {"WWW-Authenticate": f'Bearer resource_metadata="{self.base}{self.resource}"'}
        session = patch.object(monitor.requests, "Session")
        factory = session.start()
        self.addCleanup(session.stop)
        self.request = factory.return_value.__enter__.return_value.request

    def responses(self, status=401, challenge=None):
        return [
            Mock(status_code=200, json=lambda: self.metadata),
            Mock(status_code=200, json=lambda: self.metadata),
            Mock(status_code=200, json=lambda: self.issuer),
            Mock(status_code=status, headers=self.challenge if challenge is None else challenge),
            Mock(status_code=200, json=lambda: self.payload),
        ]

    def probe(self, base=None):
        monitor.check_public(base or self.base, "probe-token", "probe", "note")

    def test_full_probe(self):
        self.request.side_effect = self.responses()
        self.probe()
        calls = self.request.call_args_list
        self.assertEqual([call.args[1] for call in calls],
                         [self.base + path for path in (
                             self.resource, self.resource + "/mcp",
                             "/.well-known/oauth-authorization-server", "/mcp", "/mcp")])
        self.assertTrue(all(call.kwargs["allow_redirects"] is False for call in calls))
        self.assertNotIn("Authorization", calls[-2].kwargs["headers"])
        self.assertEqual(calls[-1].kwargs["headers"]["Authorization"], "Bearer probe-token")
        self.assertEqual(calls[-1].kwargs["json"]["params"]["arguments"], {"query": "probe", "k": 1})

    def test_rejects_non_https_or_embedded_credentials(self):
        for base in ("http://rag.example", "https://user@rag.example"):
            with self.subTest(base=base), self.assertRaisesRegex(ValueError, "HTTPS origin"):
                self.probe(base)
        self.request.assert_not_called()

    def test_rejects_wrong_discovery_and_anonymous_response(self):
        self.metadata["resource"] = "https://wrong.example/mcp"
        self.request.side_effect = self.responses()
        with self.assertRaisesRegex(ValueError, "protected resource"):
            self.probe()
        self.metadata["resource"] = self.base + "/mcp"
        for status, challenge in ((302, self.challenge), (401, {})):
            with self.subTest(status=status):
                self.request.side_effect = self.responses(status=status, challenge=challenge)
                with self.assertRaisesRegex(ValueError, "anonymous MCP"):
                    self.probe()

    def test_rejects_tool_error_missing_or_wrong_canary(self):
        for is_error, hits in ((True, [{"fileId": "note"}]), (False, []),
                               (False, [{"fileId": "other"}])):
            with self.subTest(is_error=is_error, hits=hits):
                self.payload["result"]["isError"] = is_error
                self.payload["result"]["content"][0]["text"] = json.dumps(
                    {"query": "probe", "hits": hits})
                self.request.side_effect = self.responses()
                with self.assertRaisesRegex(ValueError, "expected one indexed canary hit"):
                    self.probe()

    def test_request_error_does_not_report_request_details(self):
        self.request.side_effect = self.responses()[:-1] + [requests.Timeout("sensitive details")]
        with self.assertRaisesRegex(ValueError, "^authenticated MCP: request failed$"):
            self.probe()
