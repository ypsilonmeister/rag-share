#!/usr/bin/env python3
"""Check corpus freshness on the deployment host or MCP over public HTTPS."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit

import requests


def check_freshness(corpus, max_age_minutes):
    if not math.isfinite(max_age_minutes) or max_age_minutes <= 0:
        raise ValueError("freshness threshold must be finite and positive")
    from pull import lock_pull

    deadline = time.monotonic() + 300
    with (corpus / ".pull.lock").open("a+b") as lock:
        lock.seek(0)
        while True:
            try:
                lock_pull(lock)
                break
            except OSError as error:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("timed out waiting for the pull lock") from error
                time.sleep(min(0.05, remaining))
        marker = json.loads((corpus / "last-success.json").read_bytes())
        manifest = (corpus / "manifest.json").read_bytes()

    completed = datetime.fromisoformat(marker["completed_at"])
    if completed.tzinfo is None:
        raise ValueError("complete pull timestamp is missing a timezone")
    age = (datetime.now(timezone.utc) - completed).total_seconds()
    if not 0 <= age <= max_age_minutes * 60:
        raise ValueError("complete pull timestamp is stale or in the future")
    generation = hashlib.sha256(manifest).hexdigest()
    if generation != marker["manifest_sha256"]:
        raise ValueError("manifest differs from the last complete pull")
    print(f"OK pull completed_at={completed.isoformat()} manifest_sha256={generation}")


def check_public(base, token, query, file_id):
    base = base.rstrip("/")
    try:
        origin = urlsplit(base)
    except ValueError:
        raise ValueError("public base must be an HTTPS origin") from None
    if (origin.scheme != "https" or not origin.hostname or origin.username is not None
            or origin.path or origin.query or origin.fragment or "?" in base or "#" in base):
        raise ValueError("public base must be an HTTPS origin")
    if not all(value.strip() for value in (token, query, file_id)):
        raise ValueError("monitor token, canary query and file ID are required")

    resource_path = "/.well-known/oauth-protected-resource"
    mcp_url = base + "/mcp"
    with requests.Session() as session:
        # Disable ambient netrc credentials and proxy overrides.
        session.trust_env = False

        def request(stage, method, url, status, **kwargs):
            try:
                response = session.request(method, url, timeout=10,
                                           allow_redirects=False, **kwargs)
            except requests.RequestException:
                raise ValueError(f"{stage}: request failed") from None
            if response.status_code != status:
                raise ValueError(f"{stage}: expected HTTP {status}, got {response.status_code}")
            return response

        def json_object(stage, response):
            try:
                payload = response.json()
            except ValueError:
                raise ValueError(f"{stage}: invalid JSON") from None
            if not isinstance(payload, dict):
                raise ValueError(f"{stage}: expected a JSON object")
            return payload

        for path in (resource_path, resource_path + "/mcp"):
            metadata = json_object("protected resource", request(
                "protected resource", "GET", base + path, 200))
            if (metadata.get("resource") != mcp_url
                    or metadata.get("authorization_servers") != [base]):
                raise ValueError("protected resource: unexpected resource or authorization server")

        metadata = json_object("authorization server", request(
            "authorization server", "GET", base + "/.well-known/oauth-authorization-server", 200))
        expected = {"issuer": base, "authorization_endpoint": base + "/authorize",
                    "token_endpoint": base + "/token", "registration_endpoint": base + "/register"}
        if any(metadata.get(key) != value for key, value in expected.items()):
            raise ValueError("authorization server: unexpected issuer or endpoint")

        headers = {"Accept": "application/json, text/event-stream"}
        search = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "memory_search", "arguments": {"query": query, "k": 1}}}
        challenge = request("anonymous MCP", "POST", mcp_url, 401, headers=headers,
                            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        expected_challenge = f'Bearer resource_metadata="{base}{resource_path}"'
        if challenge.headers.get("WWW-Authenticate") != expected_challenge:
            raise ValueError("anonymous MCP: missing or unexpected Bearer challenge")

        # rag-share exposes a stateless JSON transport, so no session ID is needed.
        payload = json_object("authenticated MCP", request(
            "authenticated MCP", "POST", mcp_url, 200,
            headers={**headers, "Authorization": f"Bearer {token}"}, json=search))
        try:
            result = payload["result"]
            content = json.loads(result["content"][0]["text"])
            hits = content["hits"]
            valid = (payload["jsonrpc"] == "2.0" and payload["id"] == search["id"]
                     and "error" not in payload and result.get("isError", False) is False
                     and content["query"] == query and isinstance(hits, list) and len(hits) == 1
                     and hits[0]["fileId"] == file_id)
        except (KeyError, IndexError, TypeError, ValueError):
            valid = False
        if not valid:
            raise ValueError("authenticated MCP: expected one indexed canary hit")
    print("OK OAuth discovery, anonymous MCP 401, authenticated MCP search")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("check", choices=("public", "freshness"))
    parser.add_argument("--max-age-minutes", type=float, default=90)
    args = parser.parse_args()
    try:
        if args.check == "public":
            check_public(os.environ.get("RAG_SHARE_PUBLIC_BASE", ""),
                         os.environ.get("RAG_SHARE_MONITOR_TOKEN", ""),
                         os.environ.get("RAG_SHARE_MONITOR_QUERY", ""),
                         os.environ.get("RAG_SHARE_MONITOR_FILE_ID", ""))
        else:
            base = Path(os.environ.get("RAG_SHARE_DIR", Path(__file__).resolve().parent))
            check_freshness(base / "corpus", args.max_age_minutes)
    except (OSError, ValueError, TypeError, KeyError) as error:
        if args.check == "public":
            print(f"FAIL public: {error}", file=sys.stderr)
        elif isinstance(error, ValueError):
            print(f"FAIL freshness: {error}", file=sys.stderr)
        else:
            print("FAIL freshness: unable to read pull marker or manifest", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
