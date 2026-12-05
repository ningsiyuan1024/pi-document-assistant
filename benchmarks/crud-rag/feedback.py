"""Compare development-only pseudo-relevance feedback, then replay a frozen rule."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
from scipy.sparse import csc_matrix

from evidence import covered


def shortlist_similarities(rows, cache):
    def load(key):
        return np.load(cache / f"{key}.npy", mmap_mode="r")

    n = int(np.count_nonzero(load("lengths")))
    indptr = load("indptr")
    idf = 1 + np.log((1 + n) / (1 + np.diff(indptr)))
    row_ids = np.unique([idx for row in rows for idx, _ in row["ranked"]])
    count = csc_matrix((load("tf"), load("indices"), indptr), shape=(len(load("lengths")), len(idf)))
    vectors = count[row_ids].tocsr().astype(np.float64)
    vectors.data = (1 + np.log(vectors.data)) * idf[vectors.indices]
    norms = np.sqrt(vectors.multiply(vectors).sum(axis=1)).A1
    vectors = vectors.multiply((1 / norms)[:, None]).tocsr()
    for row in rows:
        ids = [idx for idx, _ in row["ranked"]]
        local = vectors[np.searchsorted(row_ids, ids)]
        yield (local @ local[:3].T).toarray()


def rerank(ranked, similarity, seeds, weight):
    if not ranked:
        return []
    scores = np.asarray([score for _, score in ranked])
    adjusted = scores / scores[0] + weight * similarity[:, :seeds].mean(axis=1)
    order = np.argsort(-adjusted, kind="stable")
    return [ranked[i][0] for i in order[:5]]


def evaluate(rows, sim, seeds, weight):
    result = {str(n): dict(n=0, before=0, after=0, gains=0, losses=0,
                           before_sources=0, after_sources=0) for n in (1, 2, 3)}
    flips = []
    for row, similarity in zip(rows, sim, strict=True):
        if not all(row["gold"]):
            continue
        a = covered(row["gold"], [idx for idx, _ in row["ranked"][:5]])
        b = covered(row["gold"], rerank(row["ranked"], similarity, seeds, weight))
        s = result[str(row["source_count"])]
        s["n"] += 1
        s["before"] += all(a)
        s["after"] += all(b)
        s["before_sources"] += sum(a)
        s["after_sources"] += sum(b)
        if all(a) != all(b):
            delta = "gains" if all(b) else "losses"
            s[delta] += 1
            flips.append([row["qid"], delta])
    return result, flips


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ranks", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--rule", type=Path, required=True, help="Created on dev; required and read-only on holdout")
    args = parser.parse_args()
    rows = [json.loads(line) for line in args.ranks.read_text().splitlines()]
    partitions = {row["split"] for row in rows}
    if partitions not in ({"holdout"}, {"dev"}):
        raise ValueError("Evaluate one complete partition at a time")
    partition = partitions.pop()
    similarity = list(shortlist_similarities(rows, args.cache))
    if partition == "dev":
        grid = []
        for weight in (0., 0.35, 0.7, 1.2):
            for seeds in ([1] if not weight else [1, 2, 3]):
                strata, _ = evaluate(rows, similarity, seeds, weight)
                target = sum(strata[str(n)]["after"] / strata[str(n)]["n"] for n in (2, 3)) / 2
                grid.append(dict(seeds=seeds, weight=weight, strata=strata, target=target))
        # Equal weight to 2/3-source strata. On ties prefer the weaker intervention.
        best = max(grid, key=lambda x: (x["target"], -x["weight"], -x["seeds"]))
        rule = {"seeds": best["seeds"], "weight": best["weight"],
                "dev_ranks_sha256": hashlib.sha256(args.ranks.read_bytes()).hexdigest()}
        with args.rule.open("x", encoding="utf8") as output:
            json.dump(rule, output, indent=2)
    else:
        rule = json.loads(args.rule.read_text(encoding="utf8"))
        grid = None
    strata, flips = evaluate(rows, similarity, rule["seeds"], rule["weight"])
    report = dict(partition=partition, rule=rule, strata=strata, flips=flips, dev_grid=grid)
    args.out.write_text(json.dumps(report, indent=2), encoding="utf8")
    print(json.dumps(dict(partition=partition, rule=rule, strata=strata)))


if __name__ == "__main__":
    main()
