"""Embedding cache: a new Index() over the same directory stands for a restart.
No model is loaded; embeddings and the fingerprint are replaced."""
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

import numpy as np
from test_oauth_refresh import server


def vectors(texts):
    """Deterministic unit vectors that differ per text."""
    out = np.stack([np.random.default_rng(
        int.from_bytes(hashlib.sha256(t.encode()).digest()[:8], "big")
    ).standard_normal(768) for t in texts]).astype(np.float32)
    return out / np.linalg.norm(out, axis=1, keepdims=True)


class FakeModel:
    """Stands in for fastembed so that the real _fingerprint runs."""

    def __init__(self, snapshot):
        self.model = types.SimpleNamespace(_model_dir=Path(snapshot))


class CacheTests(unittest.TestCase):
    TEXTS = {"a": "りんごの記録", "b": "みかんの記録", "c": "ぶどうの記録"}

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cache = self.root / "index-cache"
        self.snapshot = str(self.root / "snapshots" / "rev1")
        self.fastembed_version = "0.0"
        for patcher in (
                patch.multiple(server, CORPUS_DIR=str(self.root),
                               MANIFEST_PATH=str(self.root / "manifest.json"),
                               INDEX_CACHE_DIR=str(self.cache)),
                patch.object(server.Index, "_model",
                             lambda index: FakeModel(self.snapshot)),
                patch.object(server.importlib.metadata, "version",
                             lambda name: self.fastembed_version),
                patch.object(server, "log", self.record_log)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.logs, self.calls = [], []
        self.publish(self.TEXTS)

    def record_log(self, message):
        self.logs.append(message)

    def publish(self, texts, prefix="", **meta):
        manifest = {}
        for fid, text in texts.items():
            filename = prefix + fid + ".txt"
            (self.root / filename).write_text(text, encoding="utf-8")
            manifest[fid] = {"text_file": filename, "name": fid, **meta}
        staged = self.root / "manifest.tmp"
        staged.write_text(json.dumps(manifest), encoding="utf-8")
        staged.replace(self.root / "manifest.json")

    def embed(self, texts):
        self.calls.append(list(texts))
        return vectors(texts)

    def start(self):
        """Build a fresh index; self.calls holds only its embedding calls."""
        self.logs.clear()
        self.calls = []
        index = server.Index()
        index._embed = self.embed
        index.maybe_reload()
        return index

    def results(self, index):
        hits = index.search("みかん", 5)
        pages = [index.read(fid) for fid in sorted(index.files)]
        self.calls = [call for call in self.calls if call != ["みかん"]]
        return hits, pages

    def entries(self):
        return sorted(self.cache.glob("*/*.npy"))

    def entry(self, text):
        return next(self.cache.glob(f"*/{server.entry_key([text])}.npy"))

    def ready(self):
        return [line for line in self.logs if line.startswith("index ready")]

    def test_unchanged_restart_embeds_nothing_and_returns_the_same(self):
        first = self.results(self.start())
        index = self.start()
        self.assertEqual(self.calls, [])
        self.assertIn("files=3 chunks=3 reused=0 cached=3 embedded=0", self.ready()[0])
        self.assertFalse([line for line in self.logs if line.startswith("indexed ")])
        self.assertEqual(self.results(index), first)

    def test_only_the_changed_file_is_embedded(self):
        self.start()
        self.publish(dict(self.TEXTS, b="みかんの新しい記録"))
        self.start()
        self.assertEqual(self.calls, [["みかんの新しい記録"]])
        self.assertEqual(len(self.entries()), 3)

    def test_path_name_and_stale_changes_embed_nothing(self):
        self.start()
        self.publish(self.TEXTS, prefix="next-", stale=True)
        manifest = json.loads((self.root / "manifest.json").read_text())
        manifest["a"]["name"] = "renamed"
        (self.root / "manifest.json").write_text(json.dumps(manifest))
        index = self.start()
        self.assertEqual(self.calls, [])
        page = index.read("a")
        self.assertEqual((page["title"], page["stale"]), ("renamed", True))

    def test_each_fingerprint_input_invalidates_every_entry(self):
        changes = {
            "format": lambda: patch.object(server, "INDEX_FORMAT", 2),
            "target": lambda: patch.object(server, "CHUNK_TARGET", 700),
            "overlap": lambda: patch.object(server, "CHUNK_OVERLAP", 90),
            "model": lambda: patch.object(server, "MODEL_NAME", "other"),
            "revision": lambda: patch.object(
                self, "snapshot", str(self.root / "snapshots" / "rev2")),
            "fastembed": lambda: patch.object(self, "fastembed_version", "9.9"),
        }
        for name, change in changes.items():
            with self.subTest(name):
                self.start()
                before = {path.parent for path in self.entries()}
                with change():
                    rebuilt = self.results(self.start())
                    self.assertEqual(len(self.calls), 3)
                    after = {path.parent for path in self.entries()}
                    self.assertEqual(len(after), 1)
                    self.assertFalse(before & after)
                    self.assertFalse(any(path.exists() for path in before))
                    with patch.object(server, "INDEX_CACHE_DIR",
                                      str(self.root / ("fresh-" + name))):
                        self.assertEqual(self.results(self.start()), rebuilt)

    def test_changed_chunking_output_misses_without_a_format_bump(self):
        self.start()
        real = server.chunk_spans

        def shorter(text):
            spans, headings, body_start = real(text)
            return [(start, end - 1) for start, end in spans], headings, body_start

        with patch.object(server, "chunk_spans", shorter):
            self.start()
        self.assertEqual(self.calls, [[text[:-1]] for text in self.TEXTS.values()])

    def test_interrupted_build_resumes_from_saved_entries(self):
        def failing(texts):
            if texts == [self.TEXTS["c"]]:
                raise RuntimeError("out of memory")
            return vectors(texts)

        index = server.Index()
        index._embed = failing
        index.maybe_reload()
        self.assertEqual(index.files, {})
        self.assertFalse(self.ready())
        self.assertEqual(len(self.entries()), 2)
        self.start()
        self.assertEqual(self.calls, [[self.TEXTS["c"]]])

    def test_damaged_entries_are_recomputed_and_repaired(self):
        self.start()
        path = self.entry(self.TEXTS["b"])
        good = path.read_bytes()
        original = np.load(path)

        def saved(array, **kwargs):
            buffer = io.BytesIO()
            np.save(buffer, array, **kwargs)
            return buffer.getvalue()

        damaged = {
            "truncated": good[:-10],
            "empty": b"",
            "shape": saved(original[:, :10]),
            "rows": saved(np.vstack([original, original])),
            "dtype": saved(original.astype(np.float64)),
            "nan": saved(np.full_like(original, np.nan)),
            "zero": saved(np.zeros_like(original)),
            "pickle": saved(np.array([{"x": 1}], dtype=object), allow_pickle=True),
        }
        for name, content in damaged.items():
            with self.subTest(name):
                path.write_bytes(content)
                self.start()
                self.assertEqual(self.calls, [[self.TEXTS["b"]]])
                self.assertEqual(path.read_bytes(), good)

    def test_save_failure_still_publishes(self):
        real = server.os.replace

        def replace(source, target):
            if str(target).endswith(".npy"):
                raise OSError("disk full")
            real(source, target)

        with patch.object(server.os, "replace", replace):
            index = self.start()
        self.assertEqual(len(index.search("みかん", 5)), 3)
        self.assertEqual(self.entries(), [])
        self.assertEqual(list(self.cache.glob("*/*")), [])

    def test_deleted_memory_is_pruned_and_foreign_files_remain(self):
        self.start()
        directory = self.entries()[0].parent
        removed = self.entry(self.TEXTS["a"])
        temporary = directory / ("." + "f" * 64 + ".npy.abc.tmp")
        kept = [directory / "note.npy", self.cache / "README",
                self.cache / ("e" * 16) / "mine.txt"]
        (self.cache / ("e" * 16)).mkdir()
        for path in [temporary, *kept]:
            path.write_text("x")
        remaining = {k: v for k, v in self.TEXTS.items() if k != "a"}
        self.publish(remaining)
        (self.root / "b.txt").unlink()
        self.start()
        self.assertTrue(removed.exists(), "a failed build must delete nothing")
        self.assertTrue(temporary.exists())
        self.publish(remaining)
        self.start()
        self.assertFalse(removed.exists())
        self.assertFalse(temporary.exists())
        self.assertTrue(all(path.exists() for path in kept))

    def test_unknown_revision_leaves_the_cache_alone(self):
        self.start()
        before = self.entries()
        self.publish({"a": self.TEXTS["a"]})
        self.snapshot = str(self.root / "somewhere")
        index = self.start()
        self.assertEqual(self.calls, [[self.TEXTS["a"]]])
        self.assertEqual(list(index.files), ["a"])
        self.assertEqual(self.entries(), before)

    def test_empty_memory_has_no_entry(self):
        self.publish({"empty": ""})
        index = self.start()
        self.assertEqual((self.calls, self.entries()), ([], []))
        self.assertEqual(index.read("empty")["text"], "")

    def test_empty_memory_does_not_keep_temporary_files(self):
        self.publish(dict(self.TEXTS, empty=""))
        self.start()
        temporary = self.entries()[0].parent / ("." + "f" * 64 + ".npy.abc.tmp")
        temporary.write_text("x")
        self.start()
        self.assertFalse(temporary.exists())
        self.assertEqual(len(self.entries()), 3)

    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_cache_is_private(self):
        self.start()
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o700)
        for path in self.entries():
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def check_after_cache_failure(self, running, failure, expected_calls):
        """Run failure() over a restart and over a live update."""
        changed = dict(self.TEXTS, a="りんごの新しい記録")
        if running:
            index = self.start()
            self.publish(changed)
            self.calls = []
            with failure():
                index.maybe_reload()
            self.assertEqual(index.read("a")["text"], changed["a"])
            self.assertEqual(self.calls, expected_calls(changed))
        else:
            self.start()
            with failure():
                index = self.start()
            self.assertEqual(self.calls, expected_calls(self.TEXTS))
        self.assertEqual(len(index.search("みかん", 5)), 3)

    def test_unwritable_directory_reuses_readable_entries(self):
        def failure():
            return patch.object(server.os, "makedirs",
                                side_effect=PermissionError("denied"))

        for running in (False, True):
            with self.subTest(running=running):
                self.publish(self.TEXTS)
                self.check_after_cache_failure(
                    running, failure,
                    lambda texts: [[texts["a"]]] if running else [])
                # Nothing saved for the new text, nothing pruned.
                self.assertEqual(len(self.entries()), 3)

    def test_unreadable_entry_is_the_only_one_recomputed(self):
        real = open

        def failure():
            blocked = server.entry_key([self.TEXTS["b"]]) + ".npy"

            def guarded(path, mode="r", *args, **kwargs):
                if mode == "rb" and str(path).endswith(blocked):
                    raise PermissionError("denied")
                return real(path, mode, *args, **kwargs)

            return patch("builtins.open", guarded)

        for running in (False, True):
            with self.subTest(running=running):
                self.publish(self.TEXTS)
                if running:
                    # A live update reuses unchanged files from memory, so
                    # the unreadable entry has to be the changed one.
                    index = self.start()
                    self.publish(dict(self.TEXTS, b="一時的な記録"))
                    index.maybe_reload()
                    self.publish(self.TEXTS)
                    server.save_embeddings(
                        str(self.entries()[0].parent /
                            (server.entry_key([self.TEXTS["b"]]) + ".npy")),
                        vectors([self.TEXTS["b"]]))
                    self.calls = []
                    with failure():
                        index.maybe_reload()
                    self.assertEqual(index.read("b")["text"], self.TEXTS["b"])
                else:
                    self.start()
                    with failure():
                        index = self.start()
                self.assertEqual(self.calls, [[self.TEXTS["b"]]])
                self.assertEqual(len(index.search("みかん", 5)), 3)

    def test_model_and_source_errors_keep_the_previous_index(self):
        index = self.start()
        self.publish(dict(self.TEXTS, a="新"))
        self.logs.clear()
        for failure in (
                patch.object(index, "_fingerprint", side_effect=RuntimeError("model")),
                patch.object(index, "_embed", side_effect=OSError("model"))):
            with failure:
                index.maybe_reload()
            self.assertEqual(index.files["a"]["text"], self.TEXTS["a"])
        (self.root / "c.txt").unlink()
        index.maybe_reload()
        self.assertEqual(index.files["a"]["text"], self.TEXTS["a"])
        self.assertFalse(self.ready())

    def test_manifest_change_during_build_neither_publishes_nor_prunes(self):
        self.start()
        self.publish(dict(self.TEXTS, a="一回目"))
        index = server.Index()

        def embed(texts):
            self.publish(dict(self.TEXTS, a="一回目"), stale=True)
            return self.embed(texts)

        index._embed = embed
        self.logs.clear()
        index.maybe_reload()
        self.assertFalse(self.ready())
        self.assertEqual(len(self.entries()), 4)
        self.calls = []
        index.maybe_reload()
        self.assertEqual(self.calls, [])
        self.assertIn("cached=3 embedded=0", self.ready()[0])
        self.assertEqual(len(self.entries()), 3)


class ModelTests(unittest.TestCase):
    def test_model_is_created_once_and_embeds_one_text_per_run(self):
        created, batches = [], []
        release = threading.Event()

        class TextEmbedding:
            def __init__(self, **kwargs):
                created.append(kwargs)
                release.wait(timeout=1)

            def embed(self, texts, batch_size):
                batches.append(batch_size)
                return [np.ones(768) for _ in texts]

        fake = types.ModuleType("fastembed")
        fake.TextEmbedding = TextEmbedding
        with patch.dict(sys.modules, {"fastembed": fake}):
            index = server.Index()
            threads = [threading.Thread(target=index._model) for _ in range(8)]
            for thread in threads:
                thread.start()
            release.set()
            for thread in threads:
                thread.join(timeout=5)
            index._embed(["x"])
        self.assertEqual(len(created), 1)
        # Measured: disabling the arena raises the peak of a full build.
        self.assertNotIn("enable_cpu_mem_arena", created[0])
        self.assertEqual(batches, [1])


if __name__ == "__main__":
    unittest.main()
