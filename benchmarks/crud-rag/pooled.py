"""Source-document diagnostics on the pooled CRUD-RAG QA reference texts."""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
from corpus import REVISION, SPLIT_SHA256, questions
from dense import BATCH_SIZE, DIMENSION, QUERY_PREFIX, Encoder, file_hash, profile
from evidence import split_for_event

BACKEND = Path(__file__).resolve().parents[2] / "backend"
sys.path.insert(0, str(BACKEND))
from app.retrieval.bm25 import BM25Index


def text_id(text):
    return sha256(text.encode("utf8")).hexdigest()


def vectors(texts, role, encoder, directory):
    ids = sorted(texts)
    # Quantized activation scales depend on batch membership. Sort by text length
    # and use the SHA as tie-breaker for both articles and prefixed questions.
    schedule = sorted(range(len(ids)), key=lambda j: (len(texts[ids[j]]), ids[j]))
    config = {**profile(), "corpus": "pooled-qa", "doc_dtype": "float32", "role": role}
    key = text_id(json.dumps(config, sort_keys=True) + "".join(text_id(texts[i]) for i in ids))
    path = directory / f"{role}-{key}.npy"
    if path.exists():
        array = np.load(path, allow_pickle=False)
    else:
        array = np.empty((len(ids), DIMENSION), dtype=np.float32)
        for start in range(0, len(schedule), BATCH_SIZE):
            batch = schedule[start : start + BATCH_SIZE]
            array[batch] = encoder.encode([texts[ids[i]] for i in batch])
        with NamedTemporaryFile(dir=directory, delete=False, suffix=".tmp") as scratch:
            np.save(scratch, array, allow_pickle=False)
        Path(scratch.name).replace(path)
    if (
        array.shape != (len(ids), DIMENSION)
        or array.dtype != np.float32
        or not np.allclose(np.linalg.norm(array, axis=1), 1.0, atol=0.001)
    ):
        raise ValueError(f"Invalid vectors in {path}")
    return ids, array


def rankings(index, query, position, similarity):
    # Several RRF candidates can have zero BM25 score. Preserve the archived
    # dense-matrix convention: all documents have a rank, with SHA-ordered ties.
    scores = np.zeros(len(position), dtype=np.float64)
    for hit in index.search(query, top_k=len(position)):
        scores[position[hit["id"]]] = hit["score"]
    lexical = np.argsort(-scores, kind="stable")
    semantic = np.argsort(-similarity, kind="stable")
    candidates = lexical[:50]
    cos = similarity[candidates]
    blend = scores[candidates] / max(scores[lexical[0]], 1e-12) + 0.5 * (cos - cos.min()) / (
        np.ptp(cos) + 1e-9
    )
    fused = 1 / (61 + np.argsort(lexical)) + 1 / (61 + np.argsort(semantic))
    return {
        "base": lexical[:5],
        "densecand0.5": candidates[np.argsort(-blend, kind="stable")[:5]],
        "rrf60": np.argsort(-fused, kind="stable")[:5],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("split", "graph", "tokenizer", "cache", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--partition", choices=("dev", "holdout"), default="holdout")
    parser.add_argument(
        "--limit", type=int, help="Score only the first N selected questions; keep the full pool"
    )
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    rows = list(questions(args.split))
    docs, queries = {}, {}
    for row in rows:
        question = row["question"]
        queries[text_id(question)] = QUERY_PREFIX + question
        for body in row["sources"]:
            doc = body.strip()
            docs[text_id(doc)] = doc
    args.cache.mkdir(parents=True, exist_ok=True)
    encoder = Encoder(args.graph, args.tokenizer)
    ids, dv = vectors(docs, "docs", encoder, args.cache)
    qids, qv = vectors(queries, "queries", encoder, args.cache)
    position = {key: j for j, key in enumerate(ids)}
    qposition = {key: j for j, key in enumerate(qids)}
    index = BM25Index()
    index.index([{"_id": key, "content": docs[key]} for key in ids])
    selected = [row for row in rows if split_for_event(row["event"]) == args.partition][: args.limit]
    args.out.mkdir(parents=True, exist_ok=True)
    counts = defaultdict(lambda: {"n": 0, "all_sources": 0, "gained": 0, "lost": 0})
    with (args.out / "pairs.jsonl").open("w", encoding="utf8") as pairs:
        for row in selected:
            qid = text_id(row["question"])
            gold = {text_id(t.strip()) for t in row["sources"]}
            rank = rankings(index, row["question"], position, dv @ qv[qposition[qid]])
            top = {arm: [ids[j] for j in result] for arm, result in rank.items()}
            baseline = gold.issubset(top["base"])
            for arm, result in top.items():
                all_hit = gold.issubset(result)
                s = counts[row["source_count"], arm]
                s["n"] += 1
                s["all_sources"] += all_hit
                s["gained"] += all_hit and not baseline
                s["lost"] += baseline and not all_hit
            print(
                json.dumps({"qid": qid, "sources": row["source_count"], "gold": sorted(gold), "top5": top}),
                file=pairs,
            )
    result = {
        "upstream": REVISION,
        "split_sha256": SPLIT_SHA256,
        "partition": args.partition,
        "query_count": len(selected),
        "corpus_count": len(ids),
        "candidate_pool": 50,
        "top_k": 5,
        "document_dtype": "float32",
        "query_dtype": "float32",
        "bm25_sha256": file_hash(BACKEND / "app/retrieval/bm25.py"),
        "strata": [dict(sources=n, arm=arm, **s) for (n, arm), s in sorted(counts.items())],
    }
    (args.out / "summary.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf8")
    print(json.dumps(result["strata"]))


if __name__ == "__main__":
    main()
