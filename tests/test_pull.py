from concurrent.futures import ThreadPoolExecutor, TimeoutError
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, call, patch

import numpy as np
import requests
import monitor
import pull
import server


class PullTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.corpus = self.root / "corpus"
        self.corpus.mkdir()
        self.key = self.root / "key.json"
        self.key.write_text("{}")
        overrides = dict(CORPUS=str(self.corpus), KEY_PATH=str(self.key),
                         FOLDER_ID="folder")
        paths = patch.multiple(pull, **overrides)
        paths.start()
        self.addCleanup(paths.stop)
        self.old = {"name": "old", "mimeType": "text/plain", "modifiedTime": "1",
                    "webViewLink": "old-link", "text_file": "note.txt"}
        self.current = dict(self.old, id="note", name="new", modifiedTime="2")
        (self.corpus / "note.txt").write_text("old text", encoding="utf-8")
        self.write_manifest({"note": self.old})

    def write_manifest(self, manifest):
        (self.corpus / "manifest.json").write_text(json.dumps(manifest))

    def manifest(self):
        return json.loads((self.corpus / "manifest.json").read_text())

    def run_pull(self, files=None, result=("ok", b"new text"), error=None,
                 folder_status=200, folder_mime=pull.FOLDER_MIME, trashed=False):
        def collect(token, folder, out):
            out.extend([self.current] if files is None else files)

        with patch.object(pull, "get_access_token", return_value="test"), \
             patch.object(pull, "collect", side_effect=collect), \
             patch.object(pull, "api_get", return_value=Mock(
                 status_code=folder_status, json=lambda: {
                     "id": "folder", "mimeType": folder_mime, "trashed": trashed})), \
             patch.object(pull, "extract", return_value=result, side_effect=error):
            return pull.main()

    def test_transient_failure_retains_old_version_and_recovers(self):
        self.assertEqual(self.run_pull(result=("error-transient-http-503", None)), 1)
        retained = self.manifest()["note"]
        self.assertEqual(retained["modifiedTime"], "1")
        self.assertEqual(retained["name"], "old")
        self.assertTrue(retained["stale"])
        self.assertEqual((self.corpus / retained["text_file"]).read_text(), "old text")
        self.current["modifiedTime"] = retained["modifiedTime"]
        self.assertEqual(self.run_pull(), 0)
        recovered = self.manifest()["note"]
        self.assertNotIn("stale", recovered)
        self.assertEqual(recovered["modifiedTime"], retained["modifiedTime"])
        self.assertEqual((self.corpus / recovered["text_file"]).read_text(), "new text")

    def test_timeout_retains_previous_copy(self):
        self.assertEqual(self.run_pull(error=requests.Timeout()), 1)
        self.assertTrue(self.manifest()["note"]["stale"])

    def run_download(self, *responses):
        with patch.object(pull, "get_access_token", return_value="test"), \
             patch.object(pull, "list_children", return_value=[self.current]), \
             patch.object(pull.requests, "get", side_effect=responses) as get, \
             patch.object(pull.time, "sleep") as sleep:
            return pull.main(), get.call_count, sleep.call_args_list

    def response(self, status, reason=None):
        response = requests.Response()
        response.status_code = status
        response._content = (b"new text" if reason is None else json.dumps(
            {"error": {"errors": [{"reason": reason}]}}).encode())
        return response

    def test_rate_limited_download_recovers_with_backoff(self):
        self.assertEqual(self.run_download(
            self.response(403, "rateLimitExceeded"), requests.Timeout(),
            self.response(503), self.response(200)),
            (0, 4, [call(1), call(2), call(4)]))
        self.assertNotIn("stale", self.manifest()["note"])
        self.assertEqual((self.corpus / self.manifest()["note"]["text_file"]).read_text(),
                         "new text")

    def test_rate_limit_exhaustion_retains_stale_copy(self):
        response = self.response(403, "userRateLimitExceeded")
        self.assertEqual(self.run_download(response, response, response, response),
                         (1, 4, [call(1), call(2), call(4)]))
        retained = self.manifest()["note"]
        text_file = retained["text_file"]
        self.assertEqual(Path(text_file).name, "note.txt")
        self.assertTrue(Path(text_file).parent.name.startswith("generation-"))
        self.assertEqual((self.corpus / text_file).read_text(), "old text")
        self.assertEqual(retained, dict(self.old, text_file=text_file, stale=True,
                                        sync_error="error-transient-http-403"))

    def test_permanent_download_failure_is_reported_without_retry(self):
        for response in (
            self.response(403, "insufficientFilePermissions"),
            self.response(403, "dailyLimitExceeded"),
            self.response(403),
            self.response(404, "notFound"),
        ):
            with self.subTest(status=response.status_code, body=response.content):
                self.write_manifest({"note": self.old})
                self.assertEqual(self.run_download(response), (1, 1, []))
                self.assertNotIn("note", self.manifest())

    def test_unlisted_cached_copy_requires_successful_refetch(self):
        self.assertEqual(self.run_download(self.response(404)), (1, 1, []))
        self.current["modifiedTime"] = self.old["modifiedTime"]
        self.assertEqual(self.run_download(self.response(200)), (0, 1, []))
        self.assertEqual((self.corpus / self.manifest()["note"]["text_file"]).read_text(),
                         "new text")

    def test_unsupported_format_does_not_retain_stale_copy(self):
        self.assertEqual(self.run_pull(result=("skip-mime", None)), 0)
        self.assertNotIn("note", self.manifest())

    def test_removed_file_is_removed_while_another_file_remains(self):
        self.assertEqual(self.run_pull(files=[dict(self.current, id="another")]), 0)
        self.assertNotIn("note", self.manifest())
        self.assertFalse((self.corpus / "note.txt").exists())
        self.assertFalse(any(self.corpus.glob("generation-*/note.txt")))

    def test_failed_new_file_has_no_fake_manifest_entry(self):
        self.assertEqual(self.run_pull(files=[dict(self.current, id="new")],
                                       result=("error-transient-http-429", None)), 1)
        self.assertNotIn("new", self.manifest())

    def test_verified_empty_folder_removes_last_memory(self):
        self.assertEqual(self.run_pull(files=[]), 0)
        self.assertEqual(self.manifest(), {})
        self.assertFalse((self.corpus / "note.txt").exists())
        self.assertFalse(any(self.corpus.glob("generation-*/note.txt")))

    def test_unverified_empty_folder_preserves_corpus(self):
        for changes in ({"folder_status": 403}, {"folder_status": 404},
                        {"folder_status": 503}, {"folder_mime": "text/plain"},
                        {"trashed": True}):
            with self.subTest(changes=changes):
                with self.assertRaises(RuntimeError):
                    self.run_pull(files=[], **changes)
                self.assertEqual(self.manifest(), {"note": self.old})
                self.assertEqual((self.corpus / "note.txt").read_text(), "old text")

    def test_complete_pull_marker_survives_partial_runs_and_advances_on_recovery(self):
        marker = self.corpus / "last-success.json"
        self.assertEqual(self.run_pull(result=("error-permanent-http-403", None)), 1)
        self.assertFalse(marker.exists())
        self.assertEqual(self.run_pull(), 0)
        first = marker.read_bytes()

        def generation():
            return sha256((self.corpus / "manifest.json").read_bytes()).hexdigest()

        self.assertEqual(json.loads(first)["manifest_sha256"], generation())
        self.current["modifiedTime"] = "3"
        for error in ("error-transient-http-503", "error-permanent-http-404"):
            with self.subTest(error=error):
                self.assertEqual(self.run_pull(result=(error, None)), 1)
                self.assertEqual(marker.read_bytes(), first)
                self.assertNotEqual(json.loads(first)["manifest_sha256"], generation())
                with self.assertRaisesRegex(ValueError, "manifest differs"):
                    monitor.check_freshness(self.corpus, 90)
        self.assertEqual(self.run_pull(), 0)
        self.assertNotEqual(marker.read_bytes(), first)
        self.assertEqual(json.loads(marker.read_bytes())["manifest_sha256"], generation())

    def test_freshness_waits_for_complete_update(self):
        self.assertEqual(self.run_pull(), 0)
        self.current["modifiedTime"] = "3"
        real_write = pull.write_atomic
        started = Event()

        def check():
            started.set()
            monitor.check_freshness(self.corpus, 90)

        with ThreadPoolExecutor(max_workers=1) as executor:
            probe = None

            def write(path, data):
                nonlocal probe
                real_write(path, data)
                if Path(path).name == "manifest.json":
                    probe = executor.submit(check)
                    self.assertTrue(started.wait(timeout=5))
                    with self.assertRaises(TimeoutError):
                        probe.result(timeout=0.25)

            with patch.object(pull, "write_atomic", side_effect=write):
                self.assertEqual(self.run_pull(), 0)
            probe.result(timeout=5)

    def test_manifest_write_failure_does_not_record_complete_pull(self):
        real_write = pull.write_atomic

        def write(path, data):
            if Path(path).name == "manifest.json":
                raise OSError("mock write failure")
            real_write(path, data)

        with patch.object(pull, "write_atomic", side_effect=write):
            with self.assertRaises(OSError):
                self.run_pull()
        self.assertFalse((self.corpus / "last-success.json").exists())

    def test_unchanged_pull_during_index_build_allows_switch(self):
        self.assertEqual(self.run_pull(), 0)
        manifest = self.manifest()
        manifest_path = self.corpus / "manifest.json"
        manifest_bytes = manifest_path.read_bytes()
        index = server.Index()

        def embed(parts):
            self.assertEqual(self.run_pull(), 0)
            return np.ones((len(parts), 768), dtype=np.float32)

        with patch.multiple(server, CORPUS_DIR=str(self.corpus),
                            MANIFEST_PATH=str(self.corpus / "manifest.json"),
                            INDEX_CACHE_DIR=str(self.root / "index-cache")), \
             patch.object(index, "_fingerprint", return_value="0" * 64), \
             patch.object(index, "_embed", side_effect=embed) as embedding:
            for _ in range(3):
                index.maybe_reload()

        self.assertIn("note", index.files)
        self.assertEqual(index.files["note"]["text"], "new text")
        self.assertEqual(self.manifest(), manifest)
        self.assertEqual(manifest_path.read_bytes(), manifest_bytes)
        monitor.check_freshness(self.corpus, 90)
        self.assertEqual(embedding.call_count, 1)

    def test_interruption_before_manifest_replace_keeps_old_generation(self):
        self.assertEqual(self.run_pull(), 0)
        previous = self.manifest()
        previous_path = self.corpus / previous["note"]["text_file"]
        next_files = [dict(self.current, modifiedTime="3")]

        def interrupt(path, data):
            staged = json.loads(data)
            self.assertEqual((self.corpus / staged["note"]["text_file"]).read_bytes(),
                             b"next text")
            self.assertEqual(self.manifest(), previous)
            self.assertEqual(previous_path.read_bytes(), b"new text")
            raise KeyboardInterrupt

        with patch.object(pull, "write_atomic", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_pull(files=next_files, result=("ok", b"next text"))
        self.assertEqual(self.manifest(), previous)
        self.assertEqual(previous_path.read_bytes(), b"new text")
        abandoned = set(self.corpus.glob("generation-*")) - {previous_path.parent}
        self.assertEqual(len(abandoned), 1)
        self.assertEqual(self.run_pull(files=next_files, result=("ok", b"next text")), 0)
        self.assertTrue(all(not path.exists() for path in abandoned))
        current = self.manifest()["note"]
        self.assertEqual((self.corpus / current["text_file"]).read_bytes(), b"next text")

    def test_pull_lock_excludes_second_process(self):
        with (self.corpus / ".pull.lock").open("a+b") as lock:
            pull.lock_pull(lock)
            result = subprocess.run(
                [sys.executable, pull.__file__],
                env={**os.environ, "RAG_SHARE_DIR": str(self.root)},
                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("pull lock unavailable", result.stderr)
        self.assertEqual(self.manifest(), {"note": self.old})
        self.assertEqual(self.run_pull(), 0)

    def test_interruption_after_manifest_replace_keeps_new_generation(self):
        publish = pull.write_atomic
        unrelated = self.corpus / "unmanaged.txt"
        unrelated.write_text("leave in place", encoding="utf-8")

        def interrupt(path, data):
            publish(path, data)
            if Path(path).name == "manifest.json":
                raise KeyboardInterrupt

        with patch.object(pull, "write_atomic", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_pull()
        current = self.manifest()["note"]
        path = self.corpus / current["text_file"]
        self.assertEqual(path.read_bytes(), b"new text")
        self.assertTrue((self.corpus / "note.txt").exists())
        self.assertEqual(self.run_pull(result=("error-transient-http-503", None)), 0)
        self.assertEqual((self.corpus / self.manifest()["note"]["text_file"]).read_bytes(),
                         b"new text")
        self.assertFalse((self.corpus / "note.txt").exists())
        self.assertEqual(self.run_pull(files=[]), 0)
        self.assertEqual(self.run_pull(files=[]), 0)
        self.assertEqual(self.manifest(), {})
        self.assertFalse((self.corpus / "note.txt").exists())
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "leave in place")
