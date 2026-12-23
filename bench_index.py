#!/usr/bin/env python3
"""Measure index build time and memory with the real model (not used by the service).

Builds a deterministic synthetic Japanese corpus in a private temporary
directory and runs each measurement in its own process:

  baseline  the server.py given by --baseline, building everything
  A         this server.py with an empty embedding cache
  B         this server.py started for real, unchanged, three times
  C         this server.py after one file changed in a new generation

Downloads the model (about 1.1 GB) once. Do not run it next to a production
server: it refuses to start with less than 3 GB of available memory.
"""
import argparse
import hashlib
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import random
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

import numpy as np
import requests

HERE = Path(__file__).resolve().parent
# Chunks per file: 163 files and 802 chunks, median 4, maximum 21.
SHAPE = {1: 15, 2: 23, 3: 30, 4: 35, 5: 15, 6: 13, 8: 12, 10: 10, 14: 6, 18: 2, 21: 2}
TOPICS = ["会議の決定事項", "旅行の持ち物と日程", "料理の下ごしらえ", "サーバーの保守手順",
          "読書の感想と引用", "家計の見直し", "自転車の整備記録", "庭の植物の世話",
          "写真の整理方法", "勉強会の発表準備"]
PHRASES = ["確認した内容を次回に引き継ぐ。", "担当と期限を決めて記録した。",
           "前回からの変更点はまとめて残す。", "費用は見積もりの範囲に収まった。",
           "天候が悪い場合は翌週に延期する。", "手順は短くして迷わないようにする。",
           "古い方針は履歴として参照できる。", "必要な道具は事前にそろえておく。",
           "気づいた点は小さくても書き留める。", "結果を見てから次の一手を決める。"]
KANA = "アイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホマミムメモラリルレロ"
TIMEOUTS = {"baseline": 3600, "A": 3600, "B": 300, "C": 300}


def unique_term(number):
    rng = random.Random(f"term-{number}")
    return "".join(rng.choice(KANA) for _ in range(8))


def document(number, sections):
    """Each level-2 section stays under the chunk target, so it is one chunk."""
    rng = random.Random(f"document-{number}")
    topic = TOPICS[number % len(TOPICS)]
    lines = [f"# {topic} {number:03d}"]
    for section in range(sections):
        body = f"固有語は{unique_term(number)}。" if section == 0 else ""
        length = rng.randint(120, 650)
        while len(body) < length:
            body += rng.choice(PHRASES)
        lines.append(f"## {topic}の項目{section + 1}\n{body}")
    return "\n\n".join(lines) + "\n"


def publish(corpus, texts, generation):
    """Publish texts as a new generation, the way pull.py does."""
    directory = corpus / generation
    directory.mkdir(parents=True)
    manifest = {}
    for fid, text in texts.items():
        (directory / f"{fid}.txt").write_text(text, encoding="utf-8")
        manifest[fid] = {"text_file": f"{generation}/{fid}.txt", "name": fid,
                         "modifiedTime": generation}
    staged = corpus / "manifest.tmp"
    staged.write_text(json.dumps(manifest), encoding="utf-8")
    staged.replace(corpus / "manifest.json")


def corpus_texts():
    counts = [count for count, files in SHAPE.items() for _ in range(files)]
    random.Random(34).shuffle(counts)
    texts = {f"doc{i:03d}": document(i, count) for i, count in enumerate(counts)}
    return texts, len(texts), sum(counts)


def queries():
    return [unique_term(i) for i in range(0, 160, 16)] + TOPICS


def memory_kb(pid, field):
    with open(f"/proc/{pid}/status") as fh:
        for line in fh:
            if line.startswith(field + ":"):
                return int(line.split()[1])
    return 0


class PeakMemory:
    """Peak RSS (kept by the kernel) and peak swap (sampled) of a process."""

    def __init__(self, pid):
        self.pid, self.rss, self.swap = pid, 0, 0
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def sample(self):
        try:
            self.rss = max(self.rss, memory_kb(self.pid, "VmHWM"))
            self.swap = max(self.swap, memory_kb(self.pid, "VmSwap"))
        except OSError:
            pass

    def run(self):
        while not self.stopped.wait(0.05):
            self.sample()

    def stop(self):
        self.sample()
        self.stopped.set()
        self.thread.join()
        return {"rss_mb": round(self.rss / 1024, 1), "swap_mb": round(self.swap / 1024, 1)}


def full_text(index, fid):
    """Follow next_offset: one page is at most 8,000 characters."""
    pages, offset = [], 0
    while offset is not None:
        page = index.read(fid, offset, 8000)
        pages.append(page["text"])
        offset = page["next_offset"]
    return "".join(pages)


def build(server_path, out):
    """Child process: build the index once and dump what it serves."""
    spec = importlib.util.spec_from_file_location("bench_server", server_path)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    lines = []
    original = server.log
    server.log = lambda message: (lines.append(message), original(message))
    index = server.Index()
    memory = PeakMemory(os.getpid())
    started = time.monotonic()
    index.maybe_reload()
    seconds = time.monotonic() - started
    peak = memory.stop()
    stat = os.stat(server.MANIFEST_PATH)
    if index.manifest_version != (stat.st_ino, stat.st_mtime_ns, stat.st_size):
        raise SystemExit("the manifest was not published")
    np.save(out + ".npy", index.emb)
    result = {"seconds": round(seconds, 2), **peak,
              "files": len(index.files), "chunks": len(index.chunks),
              "ready": next((m for m in lines if m.startswith("index ready")), None),
              "hits": {query: index.search(query, 10) for query in queries()},
              "texts": {fid: full_text(index, fid) for fid in index.files}}
    Path(out).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


def check(condition, message):
    if not condition:
        raise SystemExit("measurement failed: " + message)


def measure(name, server_path, root, env, files, chunks, expected_terms):
    out = str(root / f"{name}.json")
    subprocess.run([sys.executable, str(HERE / "bench_index.py"), "--child",
                    str(server_path), out], env=env, check=True,
                   timeout=TIMEOUTS.get(name, TIMEOUTS["B"]))
    result = json.loads(Path(out).read_text(encoding="utf-8"))
    result["embeddings"] = np.load(out + ".npy")
    check((result["files"], result["chunks"]) == (files, chunks),
          f"{name}: files/chunks {result['files']}/{result['chunks']}, "
          f"expected {files}/{chunks}")
    for term, fid in expected_terms.items():
        check(result["hits"][term][0]["fileId"] == fid, f"{name}: {term} did not find {fid}")
    return result


def counts(ready):
    return dict(part.split("=") for part in ready.split("index ready: ")[-1].split())


def serve(root, env, term, fid):
    """Start the real server and time it until HTTP search finds the known file."""
    token = secrets.token_urlsafe(32)
    (root / "tokens.json").write_text(
        json.dumps({"bench": hashlib.sha256(token.encode()).hexdigest()}))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    log_path = root / "server.log"
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "memory_search", "arguments": {"query": term, "k": 1}}}
    headers = {"Accept": "application/json, text/event-stream",
               "Authorization": f"Bearer {token}"}
    with log_path.open("w") as log, requests.Session() as session:
        session.trust_env = False
        started = time.monotonic()
        process = subprocess.Popen(
            [sys.executable, str(HERE / "server.py")], stderr=log,
            env=dict(env, RAG_SHARE_PORT=str(port), RAG_SHARE_BIND_HOSTS="127.0.0.1",
                     RAG_SHARE_PUBLIC_BASE=f"http://127.0.0.1:{port}"))
        memory = PeakMemory(process.pid)
        try:
            while True:
                check(process.poll() is None, "B: server exited: " + log_path.read_text())
                check(time.monotonic() - started < TIMEOUTS["B"], "B: timed out")
                try:
                    response = session.post(f"http://127.0.0.1:{port}/mcp", json=request,
                                            headers=headers, timeout=30)
                    response.raise_for_status()
                    hits = json.loads(response.json()["result"]["content"][0]["text"])["hits"]
                except requests.ConnectionError:
                    hits = []
                if hits:
                    seconds = time.monotonic() - started
                    break
                time.sleep(0.1)
            check(hits[0]["fileId"] == fid, f"B: first hit was {hits[0]['fileId']}")
        finally:
            peak = memory.stop()
            process.terminate()
            process.wait(timeout=30)
    ready = next((line for line in log_path.read_text().splitlines()
                  if "index ready" in line), None)
    check(ready is not None, "B: no index ready line")
    return {"seconds": round(seconds, 2), **peak, "ready": ready}


def compare(baseline, new):
    """Embedding cosine per row and ranking differences for the fixed queries."""
    a, b = baseline["embeddings"], new["embeddings"]
    check(a.shape == b.shape, "embedding shapes differ")
    cosine = float(np.min(np.sum(a * b, axis=1)))
    problems, score_diff = [], 0.0
    for query in queries():
        old = {hit["fileId"]: hit for hit in baseline["hits"][query]}
        for position, hit in enumerate(new["hits"][query][:5]):
            same = old.get(hit["fileId"])
            if same is None:
                problems.append(f"{query}: {hit['fileId']} was not in the baseline top 10")
                continue
            score_diff = max(score_diff, abs(hit["score"] - same["score"]))
            if any(hit[key] != same[key] for key in ("heading", "snippet", "offset")):
                problems.append(f"{query}: passage differs for {hit['fileId']}")
            if abs(hit["score"] - same["score"]) > 0.001 + 1e-9:
                problems.append(f"{query}: score differs for {hit['fileId']}")
            # A swap is allowed only between near-equal baseline scores.
            if abs(baseline["hits"][query][position]["score"] - same["score"]) > 0.001 + 1e-9:
                problems.append(f"{query}: order differs at position {position + 1}")
    return {"min_cosine": round(cosine, 7), "max_score_diff": round(score_diff, 4),
            "problems": problems}


def environment():
    def proc(path, key):
        with open(path) as fh:
            return next((line.split(":", 1)[1].strip() for line in fh
                         if line.startswith(key)), "?")

    return {"cpu": proc("/proc/cpuinfo", "model name"), "cpus": os.cpu_count(),
            "memory": proc("/proc/meminfo", "MemTotal"),
            "python": sys.version.split()[0],
            **{name: importlib.metadata.version(name)
               for name in ("fastembed", "onnxruntime", "numpy", "mcp")}}


def run(root, baseline_path, model_cache):
    texts, files, chunks = corpus_texts()
    corpus = root / "corpus"
    publish(corpus, texts, "generation-1")
    if model_cache:
        shutil.copytree(model_cache, root / "model-cache", symlinks=True)
    env = dict(os.environ, RAG_SHARE_DIR=str(root), PYTHONDONTWRITEBYTECODE="1")
    subprocess.run([sys.executable, "-c",
                    "import os, server; from fastembed import TextEmbedding; "
                    "TextEmbedding(model_name=server.MODEL_NAME, cache_dir=server.MODEL_CACHE)"],
                   env=env, cwd=HERE, check=True)
    env["HF_HUB_OFFLINE"] = "1"
    terms = {unique_term(i): f"doc{i:03d}" for i in range(0, 160, 16)}
    term, fid = next(iter(terms.items()))

    def child(name, server_path):
        return measure(name, server_path, root, env, files, chunks, terms)

    baseline = child("baseline", baseline_path)
    first = child("A", HERE / "server.py")
    check(counts(first["ready"])["embedded"] == str(files), "A: not every file was embedded")
    restarts, identical = [], True
    for number in range(1, 4):
        served = serve(root, env, term, fid)
        direct = child(f"B{number}", HERE / "server.py")
        for ready in (served["ready"], direct["ready"]):
            seen = counts(ready)
            check((seen["files"], seen["chunks"], seen["embedded"], seen["cached"])
                  == (str(files), str(chunks), "0", str(files)), "B: " + ready)
        identical &= (direct["hits"] == first["hits"] and direct["texts"] == first["texts"]
                      and np.array_equal(direct["embeddings"], first["embeddings"]))
        restarts.append(served)

    old_term, new_term = "旧版だけの語ヌルポヨ", "新版だけの語ペケモフ"
    changed = dict(texts)
    changed[fid] = texts[fid].rstrip("\n") + old_term + "\n"
    publish(corpus, changed, "generation-2")
    child("C-prepare", HERE / "server.py")
    changed[fid] = texts[fid].rstrip("\n") + new_term + "\n"
    publish(corpus, changed, "generation-3")
    shutil.rmtree(corpus / "generation-2")
    updated = measure("C", HERE / "server.py", root, env, files, chunks, {})
    seen = counts(updated["ready"])
    check((seen["embedded"], seen["cached"]) == ("1", str(files - 1)), "C: " + updated["ready"])
    check(new_term in updated["texts"][fid] and old_term not in updated["texts"][fid],
          "C: read does not return the new text")
    verify = subprocess.run(
        [sys.executable, "-c",
         "import sys, server; i = server.Index(); i.maybe_reload(); "
         "print(i.search(sys.argv[1], 1)[0]['fileId'])", new_term],
        env=env, cwd=HERE, check=True, capture_output=True, text=True, timeout=TIMEOUTS["C"])
    check(verify.stdout.strip() == fid, "C: search did not find the new term")

    comparison = compare(baseline, first)

    def summary(result):
        return {key: result[key] for key in ("seconds", "rss_mb", "swap_mb")}

    b_max = max(result["seconds"] for result in restarts)
    report = {
        "environment": environment(),
        "corpus": {"files": files, "chunks": chunks,
                   "characters": sum(map(len, texts.values()))},
        "baseline": summary(baseline), "A": summary(first),
        "B": [summary(result) for result in restarts], "C": summary(updated),
        "B_max_seconds": b_max, "A_over_baseline_time": round(
            first["seconds"] / baseline["seconds"], 3),
        "comparison": comparison,
        "verdict": {
            "B_within_60s": b_max <= 60,
            "A_memory_below_baseline": first["rss_mb"] + first["swap_mb"]
            < baseline["rss_mb"] + baseline["swap_mb"],
            "embeddings_match": comparison["min_cosine"] >= 0.9999,
            "search_matches_baseline": not comparison["problems"],
            "restart_identical_to_A": bool(identical),
        },
    }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--child", nargs=2, help=argparse.SUPPRESS)
    parser.add_argument("--baseline", type=Path,
                        help="server.py to compare with, e.g. from git show 6461424:server.py")
    parser.add_argument("--model-cache", type=Path, help="existing model cache to copy")
    parser.add_argument("--min-available-gb", type=float, default=3.0)
    args = parser.parse_args()
    if args.child:
        build(*args.child)
        return 0
    if not args.baseline:
        parser.error("--baseline is required")
    with open("/proc/meminfo") as fh:
        available = next(int(line.split()[1]) for line in fh
                         if line.startswith("MemAvailable:")) / 1024 / 1024
    if available < args.min_available_gb:
        print(f"not measuring: {available:.1f} GB available, "
              f"{args.min_available_gb} GB required", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="rag-bench-") as temporary:
        report = run(Path(temporary), args.baseline.resolve(), args.model_cache)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(f"```json\n{text}\n```\n")
    return 0 if all(report["verdict"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())
