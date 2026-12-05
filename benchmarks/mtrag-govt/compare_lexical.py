"""Time paired, warm in-memory searches and require every candidate ID and score to match."""
import argparse
import collections
import hashlib
import importlib.util
import json
import platform
import statistics
import time
from pathlib import Path

from benchmark import BM25Index, corpus_rows, document_id, load_queries, verify_inputs

BASELINE_SHA256 = "66fd51a7d2425da79e4ae338aad0b7348542fbb160256d4fdda1e7d334c1de56"


def timed(fn):
    start = time.perf_counter()
    result = fn()
    return result, time.perf_counter() - start


def run(cache, baseline):
    manifest = json.loads(Path(__file__).with_name("sources.json").read_text(encoding="utf-8"))
    verify_inputs(cache, manifest, fetch=False)
    if hashlib.sha256(baseline.read_bytes()).hexdigest() != BASELINE_SHA256:
        raise ValueError("Baseline module differs from the measured version")
    spec = importlib.util.spec_from_file_location("stock_bm25", baseline)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    rows = corpus_rows(cache / "govt-document.jsonl.zip")
    def key(identifier):
        return hashlib.sha256(("mtrag-govt-sdk-v1/" + identifier).encode()).digest()
    selected = set(sorted((r["document_id"] for r in rows), key=key)[:1000])
    passages = []
    for row in corpus_rows(cache / "govt-passage.jsonl.zip"):
        parent = document_id(row["_id"])
        if parent in selected:
            passages.append({"_id": row["_id"], "doc_id": parent, "content": row["text"], "source_name": row["title"]})
    queries = sorted(load_queries(cache / "govt_lastturn.jsonl").items(), key=lambda item: key(item[0]))[:12]
    engines = {"stock": module.BM25Index(), "postings": BM25Index()}
    build = {name: timed(lambda: index.index(passages))[1] for name, index in engines.items()}
    for index in engines.values():
        index.search(queries[0][1], top_k=5)
    timings = collections.defaultdict(list)
    checks = []
    for position, (qid, text) in enumerate(queries):
        responses = {}
        for name, index in engines.items():
            results = index.search(text, top_k=len(passages))
            responses[name] = [(r["id"], r["score"]) for r in results]
        if responses["stock"] != responses["postings"]:
            raise ValueError(f"Different ranking for {qid}")
        checks.append({"query_id": qid, "ranked": len(responses["stock"]),
                       "ranking_sha256": hashlib.sha256(json.dumps(responses["stock"]).encode()).hexdigest()})
        for repeat in range(4):
            order = list(engines) if (position + repeat) % 2 == 0 else list(reversed(engines))
            for name in order:
                _, duration = timed(lambda: engines[name].search(text, top_k=5))
                timings[name].append(duration * 1000)
    return {"method": "12 hash-selected official last-turn queries, four alternating warm top-5 timings per engine",
            "python": platform.python_version(), "platform": platform.platform(), "baseline_sha256": BASELINE_SHA256,
            "source_documents": len(selected), "passages": len(passages), "index_seconds": build,
            "warm_median_ms": {name: statistics.median(samples) for name, samples in timings.items()},
            "timings_ms": timings, "exact_rank_checks": checks}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, default=Path(__file__).with_name("stock_bm25.py"))
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    report = run(args.cache, args.baseline)
    args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(report["warm_median_ms"])
