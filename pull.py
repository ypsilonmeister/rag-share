#!/usr/bin/env python3
"""Pull the shared-memory Drive folder into the local rag-share corpus.

A Google service account with read-only access to the shared folder
reads Drive directly (Drive API v3 over REST), extracts plain text, and
stages a corpus generation before replacing corpus/manifest.json.
The published manifest holds both the text paths and their Drive versions.

Auth: service-account JWT bearer flow (RS256), scope drive.readonly.
Key file: sa-key.json in the data directory (mode 600, placed by the
owner; never commit it). Configuration via environment:
  RAG_SHARE_DIR       data directory (default: this script's directory)
  RAG_SHARE_FOLDER_ID the Drive folder ID to mirror (required)

Exit codes: 0 ok, 2 setup incomplete (key/folder ID missing), 1 error or busy.
"""
import base64
import hashlib
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

BASE = os.environ.get("RAG_SHARE_DIR",
                      os.path.dirname(os.path.abspath(__file__)))
CORPUS = os.path.join(BASE, "corpus")
KEY_PATH = os.path.join(BASE, "sa-key.json")
FOLDER_ID = os.environ.get("RAG_SHARE_FOLDER_ID", "")
MAX_SIZE = 5 * 1024 * 1024  # skip files larger than 5 MB (same as v1)
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/drive/v3"
RETRY_DELAYS = (1, 2, 4)
RATE_LIMIT_REASONS = {"rateLimitExceeded", "userRateLimitExceeded"}
TRANSIENT_REQUEST_ERRORS = (
    requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError,
)

EXPORT_MAP = {
    "application/vnd.google-apps.document": "text/plain",
    "application/vnd.google-apps.spreadsheet": "text/csv",
    "application/vnd.google-apps.presentation": "text/plain",
}
DOWNLOAD_MIMES = {
    "text/plain", "text/markdown", "text/csv", "application/json",
    "text/x-python", "application/sql", "text/html",
}
FOLDER_MIME = "application/vnd.google-apps.folder"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def get_access_token(key: dict) -> str:
    now = int(time.time())
    header = {"alg": "RS256", "typ": "JWT"}
    claims = {
        "iss": key["client_email"],
        "scope": "https://www.googleapis.com/auth/drive.readonly",
        "aud": TOKEN_URL,
        "iat": now,
        "exp": now + 3600,
    }
    signing_input = (
        b64url(json.dumps(header).encode()) + "."
        + b64url(json.dumps(claims).encode())
    ).encode()
    private_key = serialization.load_pem_private_key(
        key["private_key"].encode(), password=None)
    signature = private_key.sign(
        signing_input, padding.PKCS1v15(), hashes.SHA256())
    jwt_token = signing_input.decode() + "." + b64url(signature)
    r = requests.post(TOKEN_URL, data={
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": jwt_token,
    }, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"token exchange failed: {r.status_code} {r.text[:200]}")
    return r.json()["access_token"]


def retryable_response(response: requests.Response) -> bool:
    if response.status_code in {408, 429, 500, 502, 503, 504}:
        return True
    if response.status_code != 403:
        return False
    try:
        reasons = {error["reason"] for error in response.json()["error"]["errors"]}
    except (ValueError, KeyError, TypeError):
        return False
    return bool(reasons) and reasons <= RATE_LIMIT_REASONS


def api_get(token: str, url: str, **kw) -> requests.Response:
    for attempt in range(len(RETRY_DELAYS) + 1):
        exhausted = attempt == len(RETRY_DELAYS)
        try:
            response = requests.get(
                url, headers={"Authorization": f"Bearer {token}"},
                timeout=60, **kw)
        except requests.exceptions.SSLError:
            raise
        except TRANSIENT_REQUEST_ERRORS:
            if exhausted:
                raise
        else:
            if exhausted or not retryable_response(response):
                return response
        time.sleep(RETRY_DELAYS[attempt])


def list_children(token: str, folder_id: str) -> list:
    files, page_token = [], None
    while True:
        params = {
            "q": f"'{folder_id}' in parents and trashed=false",
            "pageSize": 200,
            "fields": "nextPageToken,files(id,name,mimeType,modifiedTime,size,webViewLink)",
        }
        if page_token:
            params["pageToken"] = page_token
        r = api_get(token, f"{API}/files", params=params)
        if r.status_code != 200:
            raise RuntimeError(f"files.list failed: {r.status_code} {r.text[:200]}")
        data = r.json()
        files.extend(data.get("files", []))
        page_token = data.get("nextPageToken")
        if not page_token:
            return files


def collect(token: str, folder_id: str, out: list) -> None:
    for f in list_children(token, folder_id):
        if f["mimeType"] == FOLDER_MIME:
            collect(token, f["id"], out)
        else:
            out.append(f)


def verify_folder_access(token: str, folder_id: str) -> None:
    """Confirm an empty listing belongs to an accessible, live folder."""
    r = api_get(token, f"{API}/files/{folder_id}",
                params={"fields": "id,mimeType,trashed"})
    if r.status_code != 200:
        raise RuntimeError(f"folder verification failed: {r.status_code}")
    folder = r.json()
    if (folder.get("id") != folder_id or folder.get("mimeType") != FOLDER_MIME
            or folder.get("trashed") is not False):
        raise RuntimeError("target is not a live, accessible folder")


def extract(token: str, f: dict) -> tuple:
    fid, mime = f["id"], f["mimeType"]
    if mime in EXPORT_MAP:
        r = api_get(token, f"{API}/files/{fid}/export",
                    params={"mimeType": EXPORT_MAP[mime]})
    elif mime in DOWNLOAD_MIMES or mime == "application/octet-stream":
        r = api_get(token, f"{API}/files/{fid}", params={"alt": "media"})
    else:
        return "skip-mime", None
    if r.status_code != 200:
        kind = "transient" if retryable_response(r) else "permanent"
        return f"error-{kind}-http-{r.status_code}", None
    raw = r.content
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return "skip-not-utf8", None
    if not raw.strip():
        return "skip-empty", None
    return "ok", raw


def write_atomic(path: str, data: bytes) -> None:
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def lock_pull(lock) -> None:
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def main() -> int:
    os.makedirs(CORPUS, exist_ok=True)
    # Keep the lock file in place. The OS releases the lock on close or exit.
    with open(os.path.join(CORPUS, ".pull.lock"), "a+b") as lock:
        lock.seek(0)
        try:
            lock_pull(lock)
        except OSError as exc:
            print(f"pull lock unavailable: {exc}", file=sys.stderr)
            return 1
        return pull_locked()


def pull_locked() -> int:
    if not os.path.exists(KEY_PATH):
        print(f"WAITING: service account key not found at {KEY_PATH}")
        return 2
    mode = os.stat(KEY_PATH).st_mode & 0o777
    if mode & 0o077:
        print(f"warning: {KEY_PATH} permissions are {oct(mode)}; 600 recommended")
    with open(KEY_PATH) as fh:
        key = json.load(fh)
    if not FOLDER_ID:
        print("WAITING: RAG_SHARE_FOLDER_ID is not set")
        return 2
    token = get_access_token(key)

    manifest_path = os.path.join(CORPUS, "manifest.json")
    previous_manifest = {}
    if os.path.exists(manifest_path):
        with open(manifest_path, encoding="utf-8") as fh:
            previous_manifest = json.load(fh)
    # Keep generations referenced by the live manifest. A killed pull may
    # have left unpublished files, which are safe to reclaim on the next run.
    active_dirs = {Path(meta["text_file"]).parts[0]
                   for meta in previous_manifest.values() if meta.get("text_file")}
    for directory in Path(CORPUS).glob("generation-" + "[0-9a-f]" * 32):
        if directory.name not in active_dirs and directory.is_dir():
            shutil.rmtree(directory, ignore_errors=True)
    files: list = []
    collect(token, FOLDER_ID, files)
    if not files:
        # Listing an inaccessible folder can look empty. Verify the folder
        # itself before accepting an intentional deletion of the last file.
        verify_folder_access(token, FOLDER_ID)
    generation = "generation-" + uuid4().hex
    stage = Path(CORPUS, generation)
    stage.mkdir()
    manifest = {}
    added = updated = skipped = failed = 0
    for f in files:
        fid = f["id"]
        size = int(f.get("size", 0) or 0)
        if size > MAX_SIZE:
            skipped += 1
            print(f"skip-too-large: {f['name']} ({size} bytes)")
            continue
        old = previous_manifest.get(fid)
        source = Path(CORPUS, old["text_file"]) if old else None
        reusable = source is not None and source.is_file() and source.stat().st_size > 0
        text_file = f"{generation}/{fid}.txt"
        dest = Path(CORPUS, text_file)
        changed = (not reusable or old.get("stale")
                   or old.get("modifiedTime") != f["modifiedTime"])
        if changed:
            try:
                res, raw = extract(token, f)
            except requests.exceptions.SSLError:
                res, raw = "error-permanent-request", None
            except TRANSIENT_REQUEST_ERRORS:
                res, raw = "error-transient-request", None
            except requests.RequestException:
                res, raw = "error-permanent-request", None
            if res != "ok":
                skipped += 1
                print(f"{res}: {f['name']}")
                if res.startswith("error-"):
                    failed += 1
                    if reusable and res.startswith("error-transient-"):
                        shutil.copyfile(source, dest)
                        manifest[fid] = dict(old, text_file=text_file,
                                             stale=True, sync_error=res)
                        print(f"stale-retained: {f['name']}")
                continue
            dest.write_bytes(raw)
            if old:
                updated += 1
            else:
                added += 1
        else:
            shutil.copyfile(source, dest)
        manifest[fid] = {
            "name": f["name"], "mimeType": f["mimeType"],
            "modifiedTime": f["modifiedTime"],
            "webViewLink": f.get("webViewLink", ""),
            "text_file": text_file,
        }
    legacy_files = {meta["text_file"] for fid, meta in previous_manifest.items()
                    if meta.get("text_file") == fid + ".txt" and Path(fid).name == fid}
    cleanup_path = Path(CORPUS, ".legacy-cleanup.json")
    pending = set()
    if cleanup_path.exists():
        pending.update(json.loads(cleanup_path.read_text(encoding="utf-8")))
    if legacy_files - pending:
        pending.update(legacy_files)
        # Persist the exact paths before the manifest stops referencing them.
        write_atomic(str(cleanup_path), json.dumps(sorted(pending)).encode())
    # A fresh download can repair a missing body with the same Drive metadata.
    # Only reused bodies can keep their published paths.
    unchanged = (os.path.exists(manifest_path) and not legacy_files
                 and not added and not updated
                 and manifest.keys() == previous_manifest.keys()
                 and all(dict(meta, text_file=previous_manifest[fid]["text_file"])
                         == previous_manifest[fid] for fid, meta in manifest.items()))
    if unchanged or not manifest:
        shutil.rmtree(stage)
    if not unchanged:
        for fid in previous_manifest.keys() - manifest.keys():
            print(f"removed: {fid}")
        # The manifest is the commit point. Keep the staged directory if
        # execution is interrupted near the replace.
        write_atomic(manifest_path,
                     json.dumps(manifest, ensure_ascii=False, indent=1).encode())
    # A retry can finish cleanup after an interruption at the commit point.
    active_paths = {meta["text_file"] for meta in
                    (previous_manifest if unchanged else manifest).values()}
    remaining = pending & active_paths
    for filename in sorted(pending - active_paths):
        if Path(filename).name != filename or not filename.endswith(".txt"):
            continue
        try:
            Path(CORPUS, filename).unlink(missing_ok=True)
        except OSError as exc:
            remaining.add(filename)
            print(f"legacy text cleanup failed: {exc}", file=sys.stderr)
    if pending and not remaining:
        cleanup_path.unlink()
    if not failed:
        success = {
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "manifest_sha256": hashlib.sha256(Path(manifest_path).read_bytes()).hexdigest(),
        }
        write_atomic(os.path.join(CORPUS, "last-success.json"),
                     json.dumps(success, indent=1).encode())
        print(f"PULL COMPLETE at={success['completed_at']} "
              f"manifest_sha256={success['manifest_sha256']}")
    print(f"PULL DONE files={len(manifest)} added={added} updated={updated} "
          f"skipped={skipped} failed={failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
