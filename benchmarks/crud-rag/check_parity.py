"""Check complete sparse rankings against the project BM25Index on real data."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from corpus import passages, questions, verified_shards
from evidence import split_for_event
from sparse_index import StaticBM25, bm25, build


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--split", type=Path, required=True)
    args = parser.parse_args()
    paths = verified_shards(args.corpus)
    lines = (text for p in paths for _, text in passages(p))
    docs = [text for i, text in enumerate(lines) if i % 151 == 37]
    dev = [q for q in questions(args.split) if split_for_event(q["event"]) == "dev"]
    dev.sort(key=lambda q: sha256(("parity:" + q["qid"]).encode()).digest())
    stock = bm25.BM25Index()
    stock.index([{"_id": i, "content": text} for i, text in enumerate(docs)])
    compared = 0
    max_error = 0.0
    with TemporaryDirectory() as temp:
        root = Path(temp)
        shard = root / "sample_part_1"
        shard.write_text("\n".join(docs) + "\n", encoding="utf8")
        build([shard], root / "index", 1)
        compact = StaticBM25(root / "index")
        for q in dev[:64]:
            reference = stock.search(q["question"], len(docs))
            result = compact.search(q["question"], len(docs))
            if [row["_id"] for row in reference] != [i for i, _ in result]:
                raise AssertionError(f"Rank mismatch at {q['qid']}")
            for row, (_, score) in zip(reference, result, strict=True):
                max_error = max(max_error, abs(row["score"] - score))
            compared += len(reference)
        del compact
    print(json.dumps(dict(source_rows=len(docs), queries=len(dev[:64]), compared=compared,
                          max_abs_score_difference=max_error), indent=2))
    if max_error > 1e-10:
        raise AssertionError("Score mismatch")


if __name__ == "__main__":
    main()
