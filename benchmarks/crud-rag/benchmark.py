"""Evaluate source coverage on the complete published CRUD-RAG retrieval corpus."""
from __future__ import annotations

import argparse
from collections import defaultdict
import itertools
import json
from pathlib import Path
import sys
from time import perf_counter

from corpus import REVISION, SPLIT_SHA256, questions, verified_shards
from evidence import covered, occurrences
from sparse_index import StaticBM25, build, fingerprint


def best_possible(gold, k):
    if not all(gold):
        return False
    return any(len(set().union(*choice)) <= k for choice in itertools.product(*gold))


def summarize(rows, k=5):
    scores = defaultdict(lambda: defaultdict(int))
    for row in rows:
        key = f"{row['split']}-{row['source_count']}doc"
        gold = row["gold"]
        ids = [doc for doc, _ in row["ranked"][:k]]
        hits = covered(gold, ids)
        score = scores[key]
        score["total"] += 1
        score["fully_mapped"] += int(all(gold))
        score["attainable"] += best_possible(gold, k)
        score["all_covered"] += all(hits)
        score["any_covered"] += any(hits)
        score["mappable_sources"] += sum(bool(x) for x in gold)
        score["covered_sources"] += sum(hits)
        if all(any(len(option) == 1 for option in source) for source in gold):
            score["all_sources_have_single_row"] += 1
            score["all_covered_in_single_row_stratum"] += all(hits)
    return dict(scores)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", required=True, type=Path)
    parser.add_argument("--split", required=True, type=Path)
    parser.add_argument("--cache", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--partition", choices=["dev", "holdout", "all"], default="all")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")
    args.out.mkdir(parents=True, exist_ok=True)
    started = perf_counter()
    paths = verified_shards(args.corpus)
    queries = list(questions(args.split))
    mapped, audit = occurrences(paths, queries)
    build(paths, args.cache, args.workers)
    ranker = StaticBM25(args.cache)
    if len(ranker.lengths) != audit["rows"]:
        raise ValueError("Corpus/index row count mismatch")
    staged = perf_counter()
    scores = []
    with (args.out / "ranks.jsonl").open("w", encoding="utf8") as stream:
        for q, reference in zip(queries, mapped, strict=True):
            if args.partition != "all" and reference["split"] != args.partition:
                continue
            # Neither row IDs, topic, nor gold evidence enter retrieval.
            ranked = ranker.search(q["question"])
            row = dict(reference, ranked=ranked)
            print(json.dumps(row, separators=(",", ":")), file=stream)
            scores.append(row)
    report = {
        "upstream_commit": REVISION, "question_split_sha256": SPLIT_SHA256,
        "index": fingerprint(), "corpus": audit, "queries": len(scores),
        "indexed_nonempty_token_rows": int(ranker.n), "terms": len(ranker.vocab),
        "pool_k": 32, "score_k": 5, "strata": summarize(scores),
        "setup_seconds_including_cache_load_or_build": round(staged - started, 3),
        "rank_and_score_seconds": round(perf_counter() - staged, 3),
    }
    (args.out / "summary.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    print(json.dumps({k: v for k, v in report.items() if k not in ("corpus", "index")}, indent=2))


if __name__ == "__main__":
    main()
