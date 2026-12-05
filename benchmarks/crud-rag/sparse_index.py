"""Persist a compact static index for running the project's BM25 over the full corpus."""
from __future__ import annotations

from array import array
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import gzip
from hashlib import sha256
import json
import math
from pathlib import Path
import pickle
import sys
from tempfile import TemporaryDirectory

import numpy as np
from scipy.sparse import csr_matrix

from corpus import CORPUS_TREE, passages

BACKEND = Path(__file__).resolve().parents[2] / "backend"
sys.path.insert(0, str(BACKEND))
from app.retrieval import bm25
import jieba


def fingerprint():
    return {
        "format": 1,
        "corpus_tree": CORPUS_TREE,
        "bm25_sha256": sha256(Path(bm25.__file__).read_bytes()).hexdigest(),
        "tokenizer": "jieba-" + jieba.__version__,
    }


def tokenize_shard(job):
    path, tmp = job
    output = Path(tmp) / path.name
    with gzip.open(output, "wb", compresslevel=1) as stream:
        for line, body in passages(path):
            counts = Counter(bm25.document_tokens({"content": body}))
            pickle.dump((line, counts), stream, protocol=5)
    return path.name


def build(paths, cache, workers):
    cache.mkdir(parents=True, exist_ok=True)
    manifest = cache / "index.json"
    if manifest.exists():
        if json.loads(manifest.read_text()) != fingerprint():
            raise ValueError("Cache built with different data or tokenizer. Use a new cache.")
        return
    lengths, ends = array("i"), array("i", [0])
    term_ids, tfs = array("i"), array("i")
    vocab = {}
    with TemporaryDirectory(dir=cache) as tmp, ProcessPoolExecutor(max_workers=workers) as pool:
        for name in pool.map(tokenize_shard, [(p, tmp) for p in paths]):
            with gzip.open(Path(tmp) / name, "rb") as stream:
                while True:
                    try:
                        _, counts = pickle.load(stream)
                    except EOFError:
                        break
                    lengths.append(sum(counts.values()))
                    for token, count in counts.items():
                        term_ids.append(vocab.setdefault(token, len(vocab)))
                        tfs.append(count)
                    ends.append(len(tfs))
            print(f"Indexed {name} ({len(lengths)} rows total)", file=sys.stderr, flush=True)
    matrix = csr_matrix((np.asarray(tfs), np.asarray(term_ids), np.asarray(ends)),
                        shape=(len(lengths), len(vocab))).tocsc()
    for name, data in (("indptr", matrix.indptr), ("indices", matrix.indices),
                       ("tf", matrix.data), ("lengths", np.asarray(lengths))):
        np.save(cache / name, data)
    (cache / "vocab.json").write_text(json.dumps(vocab, ensure_ascii=False), encoding="utf-8")
    manifest.write_text(json.dumps(fingerprint(), indent=2), encoding="utf-8")


class StaticBM25:
    def __init__(self, cache):
        def load(name):
            return np.load(cache / f"{name}.npy", mmap_mode="r")

        self.lengths = load("lengths")
        self.indptr, self.indices, self.tf = load("indptr"), load("indices"), load("tf")
        self.vocab = json.loads((cache / "vocab.json").read_text(encoding="utf-8"))
        self.n = np.count_nonzero(self.lengths)
        self.avg_len = self.lengths.sum() / self.n
        defaults = bm25.BM25Index()
        self.k1 = defaults.k1
        self.b = defaults.b

    def search(self, query, k=32):
        qf = Counter(bm25.tokenize(query))
        score = np.zeros(len(self.lengths))
        # Stock uses a stable score sort of a dict populated in first query-term
        # order; inside a posting list, ties keep corpus insertion order.
        first = np.full(len(score), len(qf), dtype=np.int32)
        for ordinal, (term, qt) in enumerate(qf.items()):
            ti = self.vocab.get(term)
            if ti is None:
                continue
            start, end = self.indptr[ti:ti+2]
            ids, tf = self.indices[start:end], self.tf[start:end]
            first[ids] = np.minimum(first[ids], ordinal)
            df = int(end - start)
            idf = math.log(1 + (int(self.n) - df + 0.5) / (df + 0.5))
            denom = tf + self.k1 * (1 - self.b + self.b * self.lengths[ids] / self.avg_len)
            score[ids] += idf * (tf * (self.k1 + 1)) / denom * qt
        hits = np.flatnonzero(score > 0)
        if k <= 0:
            return []
        if len(hits) > k:
            threshold = np.partition(score[hits], -k)[-k]
            hits = hits[score[hits] >= threshold]
        result_ids = hits[np.lexsort((hits, first[hits], -score[hits]))[:k]]
        return [(int(i), float(score[i])) for i in result_ids]
