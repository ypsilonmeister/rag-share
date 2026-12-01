from concurrent.futures import ThreadPoolExecutor, TimeoutError
from hashlib import sha256
import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch

import requests
import monitor
import pull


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
                         STATE_PATH=str(self.root / "state.json"), FOLDER_ID="folder")
        paths = patch.multiple(pull, **overrides)
        paths.start()
        self.addCleanup(paths.stop)
        self.old = {"name": "old", "mimeType": "text/plain", "modifiedTime": "1",
                    "webViewLink": "old-link", "text_file": "note.txt"}
        self.current = dict(self.old, id="note", name="new", modifiedTime="2")
        (self.corpus / "note.txt").write_text("old text", encoding="utf-8")
        self.write_manifest({"note": self.old})
        Path(pull.STATE_PATH).write_text(json.dumps({"note": "1"}))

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
        self.assertEqual(self.run_pull(result=("error-http-503", None)), 1)
        retained = self.manifest()["note"]
        self.assertEqual(retained["modifiedTime"], "1")
        self.assertEqual(retained["name"], "old")
        self.assertTrue(retained["stale"])
        self.assertEqual((self.corpus / "note.txt").read_text(), "old text")
        self.assertEqual(json.loads(Path(pull.STATE_PATH).read_text())["note"], "1")
        self.assertEqual(self.run_pull(), 0)
        self.assertNotIn("stale", self.manifest()["note"])
        self.assertEqual(self.manifest()["note"]["modifiedTime"], "2")

    def test_timeout_retains_previous_copy(self):
        self.assertEqual(self.run_pull(error=requests.Timeout()), 1)
        self.assertTrue(self.manifest()["note"]["stale"])

    def test_unsupported_format_does_not_retain_stale_copy(self):
        self.assertEqual(self.run_pull(result=("skip-mime", None)), 0)
        self.assertNotIn("note", self.manifest())

    def test_removed_file_is_removed_while_another_file_remains(self):
        self.assertEqual(self.run_pull(files=[dict(self.current, id="another")]), 0)
        self.assertNotIn("note", self.manifest())
        self.assertFalse((self.corpus / "note.txt").exists())

    def test_failed_new_file_has_no_fake_manifest_entry(self):
        self.assertEqual(self.run_pull(files=[dict(self.current, id="new")],
                                       result=("error-http-429", None)), 1)
        self.assertNotIn("new", self.manifest())

    def test_verified_empty_folder_removes_last_memory(self):
        self.assertEqual(self.run_pull(files=[]), 0)
        self.assertEqual(self.manifest(), {})
        self.assertEqual(json.loads(Path(pull.STATE_PATH).read_text()), {})
        self.assertFalse((self.corpus / "note.txt").exists())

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
        self.assertEqual(self.run_pull(result=("error-http-403", None)), 0)
        self.assertFalse(marker.exists())
        self.assertEqual(self.run_pull(), 0)
        first = marker.read_bytes()

        def generation():
            return sha256((self.corpus / "manifest.json").read_bytes()).hexdigest()

        self.assertEqual(json.loads(first)["manifest_sha256"], generation())
        self.current["modifiedTime"] = "3"
        for status, code in ((503, 1), (404, 0)):
            with self.subTest(status=status):
                self.assertEqual(self.run_pull(result=(f"error-http-{status}", None)), code)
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
                if path == pull.STATE_PATH:
                    probe = executor.submit(check)
                    self.assertTrue(started.wait(timeout=5))
                    with self.assertRaises(TimeoutError):
                        probe.result(timeout=0.25)

            with patch.object(pull, "write_atomic", side_effect=write):
                self.assertEqual(self.run_pull(), 0)
            probe.result(timeout=5)

    def test_state_write_failure_does_not_record_complete_pull(self):
        real_write = pull.write_atomic

        def write(path, data):
            if path == pull.STATE_PATH:
                raise OSError("mock write failure")
            real_write(path, data)

        with patch.object(pull, "write_atomic", side_effect=write):
            with self.assertRaises(OSError):
                self.run_pull()
        self.assertFalse((self.corpus / "last-success.json").exists())
