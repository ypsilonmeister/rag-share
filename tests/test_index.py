import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import numpy as np
from test_oauth_refresh import server


class IndexTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        paths = patch.multiple(server, CORPUS_DIR=str(self.root),
                               MANIFEST_PATH=str(self.root / "manifest.json"),
                               INDEX_CACHE_DIR=str(self.root / "index-cache"))
        paths.start()
        self.addCleanup(paths.stop)
        self.index = server.Index()
        fingerprint = patch.object(self.index, "_fingerprint", return_value="0" * 64)
        fingerprint.start()
        self.addCleanup(fingerprint.stop)
        self.embed = patch.object(self.index, "_embed", side_effect=self.vectors)
        self.embedding = self.embed.start()
        self.addCleanup(self.embed.stop)

    @staticmethod
    def vectors(texts):
        vectors = np.zeros((len(texts), 768), dtype=np.float32)
        vectors[:, 0] = 1
        return vectors

    def write(self, manifest, texts=None):
        for filename, text in (texts or {}).items():
            (self.root / filename).write_text(text, encoding="utf-8")
        staged = self.root / "manifest.tmp"
        staged.write_text(json.dumps(manifest), encoding="utf-8")
        staged.replace(self.root / "manifest.json")

    def test_read_all_pages_including_match_after_snippet(self):
        text = "前半" * 500 + "検索対象の重要な規約" + "後半" * 2000
        self.write({"note": {"text_file": "note.txt", "name": "guide",
                             "modifiedTime": "1"}}, {"note.txt": text})
        result = self.index.search("重要な規約", 5)
        file_id = result[0]["fileId"]
        offset, pages = 0, []
        while offset is not None:
            page = self.index.read(file_id, offset, 201)
            self.assertLessEqual(len(page["text"]), 201)
            pages.append(page["text"])
            offset = page["next_offset"]
        self.assertEqual("".join(pages), text)

    def test_unknown_file_and_path_inputs_are_rejected(self):
        for file_id in ("missing", "../server.py", str(self.root / "secret.txt")):
            with self.subTest(file_id=file_id), self.assertRaises(ValueError):
                self.index.read(file_id)

    def test_page_bounds(self):
        self.write({"note": {"text_file": "note.txt"}}, {"note.txt": "abc"})
        for offset, limit in ((-1, 10), (0, 0), (0, 8001)):
            with self.assertRaises(ValueError):
                self.index.read("note", offset, limit)
        self.assertEqual(self.index.read("note", 20)["text"], "")
        self.assertIsNone(self.index.read("note", 20)["next_offset"])

    def test_deleted_memory_cannot_be_read(self):
        self.write({"note": {"text_file": "note.txt"}}, {"note.txt": "abc"})
        self.assertEqual(self.index.read("note")["text"], "abc")
        self.write({})
        with self.assertRaises(ValueError):
            self.index.read("note")

    def test_correction_is_attached_outside_top_k_and_history_is_retained(self):
        old = '---\nid: original\ndate: 2025-01-01\nstatus: active\n---\n旧決定の固有語'
        new = ('---\nid: correction\ndate: 2026-01-01\nstatus: active\n'
               'supersedes: ["original"]\n---\n新しい方針')
        self.write({fid: {"text_file": fid + ".txt", "name": fid}
                    for fid in ("old", "new")}, {"old.txt": old, "new.txt": new})
        hit = self.index.search("旧決定の固有語", 1)[0]
        self.assertEqual(hit["fileId"], "old")
        self.assertEqual(hit["superseded_by"][0]["fileId"], "new")
        self.assertEqual(hit["superseded_by"][0]["record"]["date"], "2026-01-01")
        self.assertEqual(self.index.read("old")["text"], old)
        self.assertEqual(self.index.read("new")["text"], new)
        self.assertEqual(self.index.read("old")["superseded_by"], hit["superseded_by"])

    def test_correction_cycles_and_duplicate_ids_are_safe(self):
        files = {
            "a": {"meta": {}, "record": {"id": "A", "supersedes": ["B"]}},
            "b": {"meta": {}, "record": {"id": "B", "supersedes": ["A"]}},
        }
        self.assertEqual(len(server.record_context("a", files)["superseded_by"]), 1)
        files["duplicate"] = {"meta": {}, "record": {"id": "A"}}
        self.assertEqual(server.record_context("a", files)["superseded_by"], [])

    def test_legacy_and_invalid_front_matter(self):
        for text in ("legacy text", "---\nid: [\n---\ntext", "---\n- list\n---\ntext"):
            self.assertEqual(server.memory_metadata(text), {})

    def test_missing_file_is_retried_without_manifest_change(self):
        self.write({"note": {"text_file": "note.txt", "modifiedTime": "1"}})
        self.index.maybe_reload()
        self.assertNotIn("note", self.index.files)
        mtime = (self.root / "manifest.json").stat().st_mtime_ns
        (self.root / "note.txt").write_text("recovered")
        self.assertEqual(self.index.read("note")["text"], "recovered")
        self.assertEqual((self.root / "manifest.json").stat().st_mtime_ns, mtime)

    def test_unreadable_update_keeps_old_text_then_recovers(self):
        self.write({"note": {"text_file": "note.txt", "modifiedTime": "1"}},
                   {"note.txt": "old"})
        self.assertEqual(self.index.read("note")["text"], "old")
        self.write({"note": {"text_file": "new.txt", "modifiedTime": "2"}})
        self.assertEqual(self.index.read("note")["text"], "old")
        (self.root / "new.txt").write_text("updated")
        self.assertEqual(self.index.read("note")["text"], "updated")

    def test_metadata_updates_without_reembedding(self):
        meta = {"text_file": "note.txt", "modifiedTime": "1", "name": "old",
                "webViewLink": "old-link", "stale": True}
        self.write({"note": meta}, {"note.txt": "unchanged"})
        self.index.maybe_reload()
        self.assertTrue(self.index.search("unchanged", 1)[0]["stale"])
        self.embedding.reset_mock()
        new_meta = dict(meta, name="新しい名前", webViewLink="new-link", stale=False)
        self.write({"note": new_meta})
        page = self.index.read("note")
        self.embedding.assert_not_called()
        self.assertEqual(page["title"], "新しい名前")
        self.assertEqual(page["webViewLink"], "new-link")
        self.assertFalse(page["stale"])
        self.assertIn("新しい名前", self.index.docs[0])
        hit = self.index.search("新しい名前", 1)[0]
        self.assertEqual(hit["title"], "新しい名前")
        self.assertEqual(hit["webViewLink"], "new-link")
        self.assertFalse(hit["stale"])

    def test_changed_text_path_is_loaded_even_with_same_version(self):
        self.write({"note": {"text_file": "note.txt", "modifiedTime": "1"}},
                   {"note.txt": "old"})
        self.index.maybe_reload()
        self.write({"note": {"text_file": "new.txt", "modifiedTime": "1"}},
                   {"new.txt": "new"})
        self.assertEqual(self.index.read("note")["text"], "new")

    def test_embedding_failure_keeps_entire_previous_index(self):
        self.write({"old": {"text_file": "old.txt"}}, {"old.txt": "old text"})
        self.index.maybe_reload()
        self.write({"new": {"text_file": "new.txt"}}, {"new.txt": "new text"})
        with patch.object(self.index, "_embed", side_effect=RuntimeError("failed")):
            self.assertEqual(self.index.read("old")["text"], "old text")
            with self.assertRaises(ValueError):
                self.index.read("new")
        self.assertEqual(self.index.read("new")["text"], "new text")
        self.assertEqual([hit["fileId"] for hit in self.index.search("new", 5)], ["new"])

    def test_search_and_read_use_old_index_during_build(self):
        self.write({"old": {"text_file": "old.txt"}}, {"old.txt": "old text"})
        self.index.maybe_reload()
        self.write({"new": {"text_file": "new.txt"}}, {"new.txt": "new text"})
        started, resume = threading.Event(), threading.Event()

        def embed(texts):
            if texts == ["new text"]:
                started.set()
                if not resume.wait(timeout=5):
                    raise TimeoutError("test did not release the builder")
            return self.vectors(texts)

        self.embedding.side_effect = embed
        build = threading.Thread(target=self.index.maybe_reload)
        build.start()
        try:
            self.assertTrue(started.wait(timeout=5))
            self.assertEqual(self.index.read("old")["text"], "old text")
            self.assertEqual([hit["fileId"] for hit in self.index.search("old", 5)], ["old"])
            self.assertFalse(resume.is_set())
        finally:
            resume.set()
            build.join(timeout=5)
        self.assertFalse(build.is_alive())
        self.assertIn("new", self.index.files)
        self.assertEqual(self.index.read("new")["text"], "new text")

    def search_one(self, text, query):
        self.write({"note": {"text_file": "note.txt", "name": "note"}},
                   {"note.txt": text})
        return self.index.search(query, 5)[0]

    def test_snippet_shows_the_match_not_the_chunk_start(self):
        text = "## 運用\n\n" + "無関係な文。" * 90 + "\n- 決定: 集合は駅前に変更\n- 次の行"
        hit = self.search_one(text, "集合は駅前に変更")
        self.assertIn("集合は駅前に変更", hit["snippet"])
        self.assertLessEqual(len(hit["snippet"]), 200)

    def test_front_matter_ranks_a_file_but_is_not_the_snippet(self):
        text = "---\ntitle: 記録\ntags: [固有タグ]\n---\n\n## 本題\n\n本文です。"
        hit = self.search_one(text, "固有タグ")
        self.assertEqual(hit["snippet"], "## 本題 本文です。")
        self.assertEqual(hit["heading"], "本題")
        only = "---\ntitle: 固有タグ\n---\n"
        self.assertIn("固有タグ", self.search_one(only, "固有タグ")["snippet"])

    def test_offset_opens_the_matching_section_in_memory_read(self):
        text = ("---\ntitle: x\n---\r\n\r\n# 週次\n\n## 1. 前半\n\n" + "あ" * 700
                + "\n\n## 2. 後半\n\n### 決定\n- 会場は図書館にする\n")
        hit = self.search_one(text, "会場は図書館にする")
        self.assertEqual(hit["heading"], "週次 > 2. 後半 > 決定")
        page = self.index.read("note", hit["offset"], 100)
        self.assertTrue(page["text"].startswith("## 2. 後半"))
        self.assertIn("会場は図書館にする", page["text"])

    def test_match_past_the_first_window_of_a_long_paragraph(self):
        text = "## 長文\n" + "あ" * 3000 + "目印の言葉" + "い" * 3000
        hit = self.search_one(text, "目印の言葉")
        self.assertIn("目印の言葉", hit["snippet"])
        self.assertEqual(hit["heading"], "長文")
        self.assertIn("目印の言葉", self.index.read("note", hit["offset"], 800)["text"])

    def test_semantic_only_hit_falls_back_to_passage_start(self):
        hit = self.search_one("## 見出し\n\n本文です。", "xyz")
        self.assertEqual(hit["snippet"], "## 見出し 本文です。")
        self.assertEqual(hit["offset"], 0)


class ChunkTests(unittest.TestCase):
    def chunks(self, text):
        return [text[a:b] for a, b in server.chunk_spans(text)[0]]

    def test_sections_are_not_mixed_and_headings_keep_their_text(self):
        text = "# 題\n\n" + "\n\n".join(
            f"## {i}\n\n- 事実: " + "あ" * 230 for i in range(6))
        chunks = self.chunks(text)
        self.assertEqual(len(chunks), 6)
        self.assertTrue(chunks[0].startswith("# 題\n\n## 0"))
        for i, chunk in enumerate(chunks):
            self.assertIn(f"## {i}\n\n- 事実", chunk)
            self.assertEqual(chunk.count("## "), 1)

    def test_subheading_moves_with_its_text_on_overflow(self):
        text = ("## 親\n\n" + "あ" * 700 + "\n\n### 子\n\n" + "い" * 300)
        self.assertEqual([c[:5].strip() for c in self.chunks(text)], ["## 親", "### 子"])

    def test_hash_lines_in_code_fences_are_not_headings(self):
        text = "## 手順\n\n```sh\n# コメント\n\n## これも\n```\n\n終わり"
        spans, headings, _ = server.chunk_spans(text)
        self.assertEqual([title for _, _, title in headings], ["手順"])
        self.assertEqual(len(spans), 1)

    def test_all_text_is_covered(self):
        text = ("---\nid: a\n---\nまえがき\n\n# A\n## B\n" + "う" * 2000
                + "\n\n" + "え" * 1000 + "\n\n" + "お" * 500 + "\n### C")
        covered = set()
        for start, end in server.chunk_spans(text)[0]:
            self.assertLess(start, end)
            covered.update(range(start, end))
        self.assertEqual([c for i, c in enumerate(text)
                          if i not in covered and not c.isspace()], [])

    def test_empty_text(self):
        self.assertEqual(self.chunks(""), [])
        self.assertEqual(self.chunks(" \n\n"), [])
