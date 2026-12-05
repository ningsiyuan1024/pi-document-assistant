"""Rerank frozen lexical shortlists with a local Chinese BGE encoder."""
from __future__ import annotations

import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from time import perf_counter

import numpy as np
import onnxruntime as ort
import tokenizers

from corpus import CORPUS_TREE, SPLIT_SHA256, passages, questions, verified_shards
from evidence import covered, split_for_event

MODEL_COMMIT = "75c43b069aac4d136ba6bc1122f995fedcfd2781"
MODEL_SHA = "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc"
TOKENIZER_SHA = "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26"
QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："
BATCH_SIZE = 8
DIMENSION = 512


def file_hash(path):
    return sha256(path.read_bytes()).hexdigest()


class Encoder:
    def __init__(self, graph, tokenizer_file):
        if file_hash(graph) != MODEL_SHA or file_hash(tokenizer_file) != TOKENIZER_SHA:
            raise ValueError("Encoder or tokenizer differs from the pinned BGE artefact")
        self.tokenizer = tokenizers.Tokenizer.from_file(str(tokenizer_file))
        self.tokenizer.enable_truncation(max_length=256)
        self.tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 3
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(graph), sess_options=options, providers=["CPUExecutionProvider"])

    def encode(self, texts):
        encoded = self.tokenizer.encode_batch(texts)
        feed = {key: np.asarray([getattr(row, field) for row in encoded], dtype=np.int64)
                for key, field in (("input_ids", "ids"), ("attention_mask", "attention_mask"),
                                   ("token_type_ids", "type_ids"))}
        vec = self.session.run(None, feed)[0][:, 0, :]
        return vec / np.maximum(np.linalg.norm(vec, axis=1, keepdims=True), 1e-12)


def profile():
    return {
        "format": 1, "corpus_tree": CORPUS_TREE, "question_split": SPLIT_SHA256,
        "model_commit": MODEL_COMMIT, "onnx_sha256": MODEL_SHA, "tokenizer_sha256": TOKENIZER_SHA,
        "max_tokens": 256, "pooling": "CLS L2", "query_prefix": QUERY_PREFIX,
        "batch_size": BATCH_SIZE, "batch_order": "text character length then record identifier",
        "doc_dtype": "float16", "query_dtype": "float32", "score_dtype": "float32 dot, float64 blend",
        "ort": ort.__version__, "tokenizers": tokenizers.__version__, "numpy": np.__version__,
        "provider": "CPUExecutionProvider", "intra_op_threads": 3, "inter_op_threads": 1,
    }


def encode_records(records, role, encoder, db):
    dtype = np.dtype("<f2" if role == "documents" else "<f4")
    record_ids = sorted(records, key=lambda i: (len(records[i]), i))
    prefix = json.dumps([profile(), role], sort_keys=True).encode()
    result = {}
    reused = 0
    for start in range(0, len(record_ids), BATCH_SIZE):
        group = record_ids[start:start + BATCH_SIZE]
        # Dynamic int8 activation ranges can depend on other texts in a batch.
        # Include every ordered input digest in the key, even when resuming.
        key = sha256(prefix + b"".join(sha256(records[i].encode()).digest() for i in group)).hexdigest()
        saved = db.execute("SELECT vectors FROM batches WHERE digest=?", (key,)).fetchone()
        if saved is None:
            arr = np.asarray(encoder.encode([records[i] for i in group]), dtype=dtype)
        else:
            arr = np.frombuffer(saved[0], dtype=dtype).reshape((len(group), DIMENSION))
            reused += len(group)
        if arr.shape != (len(group), DIMENSION) or not np.allclose(
                np.linalg.norm(arr.astype(np.float32), axis=1), 1.0, atol=0.001):
            raise ValueError(f"Invalid {role} embedding batch {key}")
        if saved is None:
            with db:
                db.execute("INSERT OR IGNORE INTO batches VALUES (?,?)", (key, arr.tobytes()))
        for i, vec in zip(group, arr, strict=True):
            result[i] = vec
        if start and start % 2048 == 0:
            print(f"{role}: {start + len(group)}/{len(record_ids)} encoded or reused", flush=True)
    return result, reused


def rank_blend(ranked, sim):
    base = np.asarray([score for _, score in ranked], dtype=np.float64)
    sim = np.asarray(sim, dtype=np.float32)
    if not len(base):
        return []
    scaled = (sim - sim.min()) / max(1e-8, float(np.ptp(sim)))
    blended = base / base.max() + 0.5 * scaled
    return [ranked[i][0] for i in np.argsort(-blended, kind="stable")[:5]]


def score_row(row, doc_vectors, qvec):
    ranked = row["ranked"]
    base = [i for i, _ in ranked[:5]]
    sim = np.stack([doc_vectors[i] for i, _ in ranked]).astype(np.float32) @ qvec if ranked else []
    blend = rank_blend(ranked, sim)
    out = {k: row[k] for k in ("qid", "split", "source_count")}
    out["fully_mapped"] = all(row["gold"])
    for name, ids in (("bm25", base), ("blend", blend)):
        hits = covered(row["gold"], ids)
        out[name] = dict(top5=ids, all=all(hits), any=any(hits), covered=sum(hits))
    return out


def summarize(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[f"{row['split']}-{row['source_count']}doc"].append(row)
    result = {}
    for label, group in grouped.items():
        mapped = [r for r in group if r["fully_mapped"]]
        result[label] = {
            "queries": len(group), "fully_mapped": len(mapped),
            "bm25_all": sum(r["bm25"]["all"] for r in mapped),
            "blend_all": sum(r["blend"]["all"] for r in mapped),
            "gains": sum(not r["bm25"]["all"] and r["blend"]["all"] for r in mapped),
            "losses": sum(r["bm25"]["all"] and not r["blend"]["all"] for r in mapped),
            "bm25_covered_sources": sum(r["bm25"]["covered"] for r in mapped),
            "blend_covered_sources": sum(r["blend"]["covered"] for r in mapped),
        }
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("corpus", "split", "graph", "tokenizer", "cache", "out"):
        parser.add_argument("--" + arg, type=Path, required=True)
    parser.add_argument("--ranks", type=Path, nargs="+", required=True)
    args = parser.parse_args()
    started = perf_counter()
    qrefs = {q["qid"]: q for q in questions(args.split)}
    rows = []
    seen = set()
    for path in args.ranks:
        with path.open(encoding="utf8") as stream:
            for line in stream:
                row = json.loads(line)
                q = qrefs[row["qid"]]
                if row["qid"] in seen or row["split"] != split_for_event(q["event"]) or (
                        row["source_count"] != q["source_count"] or len(row["gold"]) != q["source_count"]):
                    raise ValueError(f"Unexpected query metadata: {row['qid']}")
                seen.add(row["qid"])
                ranked = row["ranked"]
                ids = [i for i, _ in ranked]
                scores = [s for _, s in ranked]
                if (len(ranked) > 32 or len(ids) != len(set(ids)) or
                    scores != sorted(scores, reverse=True) or any(not np.isfinite(s) or s <= 0 for s in scores)):
                    raise ValueError(f"Malformed lexical shortlist: {row['qid']}")
                rows.append(row)
    if not rows:
        raise ValueError("The input contains no rankings")
    needed = {i for row in rows for i, _ in row["ranked"]}
    paths = verified_shards(args.corpus)
    docs = {i: text for i, text in enumerate(text for p in paths for _, text in passages(p)) if i in needed}
    if docs.keys() != needed:
        raise ValueError("Shortlist contains a row ID outside the verified corpus")
    qkey = {row["qid"]: sha256(qrefs[row["qid"]]["question"].encode()).hexdigest() for row in rows}
    query_text = {key: QUERY_PREFIX + qrefs[qid]["question"] for qid, key in qkey.items()}
    encoder = Encoder(args.graph, args.tokenizer)
    args.cache.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(args.cache, timeout=60)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS batches (digest TEXT PRIMARY KEY, vectors BLOB NOT NULL)")
        dv, reused_docs = encode_records(docs, "documents", encoder, db)
        qv, reused_queries = encode_records(query_text, "queries", encoder, db)
    finally:
        db.close()
    results = [score_row(row, dv, qv[qkey[row["qid"]]]) for row in rows]
    args.out.mkdir(parents=True, exist_ok=True)
    with (args.out / "pairs.jsonl").open("w", encoding="utf8") as stream:
        for row in results:
            print(json.dumps(row, separators=(",", ":")), file=stream)
    report = dict(profile=profile(), rank_file_sha256=[file_hash(p) for p in args.ranks],
                  rows=len(results), passages=len(docs), distinct_questions=len(qv),
                  reused_doc_vectors=reused_docs, reused_query_vectors=reused_queries,
                  seconds=round(perf_counter() - started, 3), strata=summarize(results))
    (args.out / "summary.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    print(json.dumps(report["strata"], indent=2))


if __name__ == "__main__":
    main()
