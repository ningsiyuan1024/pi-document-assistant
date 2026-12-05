"""Offline evaluation of WenShu's BM25 component on IBM MTRAG Human Govt."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import platform
import shutil
import sys
import time
import urllib.request
import zipfile
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path


HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / "backend"))

from app.retrieval.bm25 import BM25Index


CUTOFFS = (1, 5, 10, 20, 100)
QUERY_FILES = {"last_turn": "govt_lastturn.jsonl", "ibm_rewrite": "govt_rewrite.jsonl"}
ABSENT_QUERY = "zqxmtraggovtcontrol79d041a6b5"
GOVT_COLLECTION = "mt-rag-govt-elser-512-100-20240611"
RETRIEVAL_LABELS = {"ANSWERABLE", "PARTIAL"}


def digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def verify_inputs(cache: Path, manifest: dict, fetch: bool) -> None:
    if fetch:
        cache.mkdir(parents=True, exist_ok=True)
    for filename, entry in manifest["files"].items():
        destination = cache / filename
        if not destination.exists() and fetch:
            # Verify the full payload before moving it into the reusable cache.
            temporary = destination.with_suffix(destination.suffix + ".download")
            url = f"{manifest['raw_root']}/{manifest['revision']}/{entry['path']}"
            print(f"Downloading {filename}", file=sys.stderr, flush=True)
            with urllib.request.urlopen(url, timeout=120) as response, temporary.open("wb") as output:
                shutil.copyfileobj(response, output)
            if digest(temporary) != entry["sha256"]:
                raise ValueError(f"Downloaded SHA-256 mismatch for {filename}")
            temporary.replace(destination)
        if not destination.exists():
            raise ValueError(f"Missing {destination}. Obtain the file with --fetch.")
        if digest(destination) != entry["sha256"]:
            raise ValueError(f"SHA-256 mismatch for {destination}")


def corpus_rows(path: Path) -> Iterable[dict]:
    with zipfile.ZipFile(path) as archive, archive.open("govt.jsonl") as handle:
        for line in handle:
            yield json.loads(line)


def document_id(passage_id: str) -> str:
    parts = passage_id.rsplit("-", 2)
    if len(parts) != 3 or not all(offset.isdecimal() for offset in parts[1:]):
        raise ValueError(f"Invalid Govt passage ID {passage_id!r}")
    source, start, end = parts
    if not source or int(start) >= int(end):
        raise ValueError(f"Invalid Govt passage ID {passage_id!r}")
    return source


def load_corpus(cache: Path) -> tuple[list[dict], dict]:
    source_ids = set()
    source_rows = 0
    for row in corpus_rows(cache / "govt-document.jsonl.zip"):
        source_ids.add(row["document_id"])
        source_rows += 1
    if source_rows != len(source_ids):
        raise ValueError("Duplicate document IDs in Govt document archive")

    passages = []
    passage_ids = set()
    parent_ids = set()
    for row in corpus_rows(cache / "govt-passage.jsonl.zip"):
        passage_id = row["_id"]
        parent_id = document_id(passage_id)
        if passage_id in passage_ids or passage_id != row["id"]:
            raise ValueError(f"Duplicate or inconsistent Govt passage ID {passage_id}")
        passage_ids.add(passage_id)
        parent_ids.add(parent_id)
        # Use official text and title without re-chunking. BM25 takes the title as source_name.
        passages.append({"_id": passage_id, "doc_id": parent_id,
                         "content": row["text"], "source_name": row["title"]})
    if parent_ids - source_ids:
        raise ValueError("Govt passage IDs reference missing documents")
    stats = {
        "documents_in_document_archive": source_rows,
        "documents_represented_by_passages": len(parent_ids),
        "source_documents_without_passages": len(source_ids - parent_ids),
        "passages_in_passage_archive": len(passages),
    }
    return passages, stats


def load_queries(path: Path) -> dict[str, str]:
    queries = {}
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            row = json.loads(line)
            query_id = row["_id"]
            if query_id in queries or not row["text"].strip():
                raise ValueError(f"Duplicate ID or empty query {query_id}")
            queries[query_id] = row["text"]
    return queries


def load_qrels(path: Path) -> tuple[dict[str, set[str]], dict]:
    pairs = set()
    positives = defaultdict(set)
    grades: Counter[int] = Counter()
    with path.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            query_id, passage_id = row["query-id"], row["corpus-id"]
            if (query_id, passage_id) in pairs:
                raise ValueError(f"Duplicate qrel pair {query_id} / {passage_id}")
            pairs.add((query_id, passage_id))
            grade = int(row["score"])
            grades[grade] += 1
            if grade > 0:
                positives[query_id].add(passage_id)
    return dict(positives), {"rows": len(pairs), "grades": dict(sorted(grades.items()))}


def load_answerability(path: Path) -> dict[str, str]:
    labels = {}
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            row = json.loads(line)
            if row["Collection"] == GOVT_COLLECTION:
                query_id = row["task_id"]
                (label,) = row["Answerability"]
                if query_id in labels:
                    raise ValueError(f"Duplicate Govt task ID {query_id}")
                labels[query_id] = label
    return labels


def rank_maps(results: Iterable[dict]) -> tuple[dict[str, int], dict[str, int]]:
    passages = {}
    documents = {}
    for rank, result in enumerate(results, 1):
        passages[result["id"]] = rank
        documents.setdefault(result["doc_id"], len(documents) + 1)
    return passages, documents


def judged_ranks(positives: set[str], passages: dict, documents: dict) -> tuple[list, list]:
    passage_ranks = [{"id": pid, "rank": passages.get(pid)} for pid in sorted(positives)]
    doc_ids = sorted({document_id(pid) for pid in positives})
    document_ranks = [{"id": did, "rank": documents.get(did)} for did in doc_ids]
    return passage_ranks, document_ranks


def summarize(rows: list[dict], key: str) -> dict:
    labels = [row[key] for row in rows]
    ranks = [[item["rank"] for item in items if item["rank"] is not None] for items in labels]
    first = [min(items, default=math.inf) for items in ranks]
    metrics = {
        "queries": len(rows),
        "positive_labels": sum(map(len, labels)),
        "queries_with_no_ranked_label": sum(rank == math.inf for rank in first),
        "mrr": round(math.fsum(1 / rank for rank in first) / len(rows), 6),
        "mrr_at_10": round(math.fsum(1 / rank for rank in first if rank <= 10) / len(rows), 6),
    }
    for cutoff in CUTOFFS:
        hit_counts = [sum(rank <= cutoff for rank in items) for items in ranks]
        metrics[f"at_{cutoff}"] = {
            "queries_with_hit": sum(count > 0 for count in hit_counts),
            "positive_labels_retrieved": sum(hit_counts),
            "hit_rate": round(sum(count > 0 for count in hit_counts) / len(rows), 6),
            "macro_recall": round(math.fsum(count / len(items) for count, items in
                                            zip(hit_counts, labels, strict=True)) / len(rows), 6),
        }
    return metrics


def first_rank(items: list[dict]) -> int | None:
    return min((item["rank"] for item in items if item["rank"] is not None), default=None)


def build_row(target_id: str, source_id: str, variant: str, answerability: str, positive_ids: set[str],
              maps: tuple[dict[str, int], dict[str, int]]) -> dict:
    passage_map, doc_map = maps
    passage_ranks, document_ranks = judged_ranks(positive_ids, passage_map, doc_map)
    return {
        "variant": variant,
        "query_id": target_id,
        "retrieved_using_query_id": source_id,
        "answerability": answerability,
        "turn": int(target_id.rsplit("<::>", 1)[1]),
        "passages_ranked": len(passage_map),
        "documents_ranked": len(doc_map),
        "first_passage_rank": first_rank(passage_ranks),
        "first_document_rank": first_rank(document_ranks),
        "positive_passages": passage_ranks,
        "positive_documents": document_ranks,
    }


def summarize_variant(rows: list[dict]) -> dict:
    return {
        "passage": summarize(rows, "positive_passages"),
        "document": summarize(rows, "positive_documents"),
        "passage_by_turn": {
            name: summarize(group, "positive_passages")
            for name, group in (
                ("first_turn", [row for row in rows if row["turn"] == 1]),
                ("follow_up", [row for row in rows if row["turn"] > 1]),
            )
            if group
        },
        "passage_by_answerability": {
            label: summarize(group, "positive_passages")
            for label in sorted(RETRIEVAL_LABELS)
            if (group := [row for row in rows if row["answerability"] == label])
        },
    }


def paired_ranks(last: list[dict], rewrite: list[dict], key: str) -> dict:
    before = [row[key] if row[key] is not None else math.inf for row in last]
    after = [row[key] if row[key] is not None else math.inf for row in rewrite]
    pairs = list(zip(before, after, strict=True))
    return {
        "improved": sum(end < start for start, end in pairs),
        "unchanged": sum(end == start for start, end in pairs),
        "worsened": sum(end > start for start, end in pairs),
        "gained_top_10": sum(end <= 10 < start for start, end in pairs),
        "lost_top_10": sum(start <= 10 < end for start, end in pairs),
    }


def run(cache: Path, manifest: dict, smoke: bool) -> tuple[dict, list[dict]]:
    bm25_digest = digest(REPO / "backend/app/retrieval/bm25.py")
    # Resolve positive labels for evaluation independently of document indexing and search.
    qrels, qrel_stats = load_qrels(cache / "qrels-dev.tsv")
    labels = load_answerability(cache / "generation-reference.jsonl")
    if {query_id for query_id, label in labels.items() if label in RETRIEVAL_LABELS} != set(qrels):
        raise ValueError("Positive qrels do not cover exactly the Answerable and Partial Govt task IDs")
    queries = {variant: load_queries(cache / name) for variant, name in QUERY_FILES.items()}
    for variant, query_set in queries.items():
        if set(query_set) != set(qrels):
            raise ValueError(f"{variant}: query IDs differ from IDs with positive qrels")

    passages, corpus_stats = load_corpus(cache)
    corpus_ids = {passage["_id"] for passage in passages}
    missing = set().union(*qrels.values()) - corpus_ids
    if missing:
        raise ValueError(f"{len(missing)} positive qrel passage IDs missing from corpus")

    import jieba

    index = BM25Index()
    started = time.perf_counter()
    index.index(passages)
    indexed_passages = getattr(index, "document_count", None)
    if indexed_passages is None:
        indexed_passages = index._n  # Retain compatibility with the stock baseline implementation.
    corpus_stats["passages_in_BM25_index"] = indexed_passages
    corpus_stats["documents_in_BM25_index"] = len({row["doc_id"] for row in index._docs.values()})
    if set().union(*qrels.values()) - set(index._docs):
        raise ValueError("BM25 dropped positively labelled passages during tokenization")
    print(f"Indexed {indexed_passages:,} passages in {time.perf_counter() - started:.1f}s",
          file=sys.stderr, flush=True)

    full_ids = sorted(qrels)
    query_ids = full_ids if not smoke else [full_ids[position] for position in (0, len(full_ids) // 2, -1)]
    shift = len(full_ids) // 2
    rotated_ids = dict(zip(full_ids, full_ids[shift:] + full_ids[:shift], strict=True))
    if any(target.split("<::>")[0] == source.split("<::>")[0] for target, source in rotated_ids.items()):
        raise ValueError("Cross-conversation rotation includes the same conversation")

    results = {}
    for mode, texts in queries.items():
        rows = []
        controls_by_target = {}
        targets_by_source = {rotated_ids[query_id]: query_id for query_id in query_ids}
        search_ids = sorted(set(query_ids) | set(targets_by_source))
        search_started = time.perf_counter()
        for position, source_id in enumerate(search_ids, start=1):
            # No search constraint or feature depends on any qrel. Include all positive-score matches.
            maps = rank_maps(index.search(texts[source_id], top_k=indexed_passages))
            if source_id in query_ids:
                rows.append(build_row(source_id, source_id, mode, labels[source_id], qrels[source_id], maps))
            target_id = targets_by_source.get(source_id)
            if target_id is not None:
                controls_by_target[target_id] = build_row(
                    target_id, source_id, f"{mode}_rotated", labels[target_id], qrels[target_id], maps,
                )
            if position == 1 or position % 10 == 0 or position == len(search_ids):
                elapsed = time.perf_counter() - search_started
                print(f"{mode} {position}/{len(search_ids)} searches in {elapsed:.1f}s",
                      file=sys.stderr, flush=True)
        results[mode] = rows
        results[f"{mode}_rotated"] = [controls_by_target[qid] for qid in sorted(controls_by_target)]

    empty_count = len(index.search("", top_k=indexed_passages))
    absent_count = len(index.search(ABSENT_QUERY, top_k=indexed_passages))
    if empty_count or absent_count:
        raise ValueError("Empty or out-of-vocabulary query unexpectedly returned matches")
    summary = {
        "run": "smoke" if smoke else "full",
        "upstream_revision": manifest["revision"],
        "bm25_file_sha256": bm25_digest,
        "runtime": {"python": platform.python_version(), "jieba": jieba.__version__},
        "corpus": corpus_stats,
        "qrels": {**qrel_stats, "queries_with_positive_labels": len(qrels),
                  "unique_positive_passages": len(set().union(*qrels.values()))},
        "source_govt_tasks_by_answerability": dict(sorted(Counter(labels.values()).items())),
        "indexed_title_field": "source_name",
        "queries_evaluated_per_variant": len(query_ids),
        "queries_with_different_text": sum(queries["last_turn"][qid] != queries["ibm_rewrite"][qid]
                                           for qid in query_ids),
        "empty_query_matches": empty_count,
        "out_of_vocabulary_query_matches": absent_count,
        "ibm_rewrite_change": {
            "first_passage_rank": paired_ranks(results["last_turn"], results["ibm_rewrite"],
                                               "first_passage_rank"),
            "first_document_rank": paired_ranks(results["last_turn"], results["ibm_rewrite"],
                                                "first_document_rank"),
        },
        "variants": {variant: summarize_variant(rows) for variant, rows in results.items()},
    }
    return summary, [row for rows in results.values() for row in rows]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True, help="External IBM data directory")
    parser.add_argument("--output", type=Path, required=True, help="Directory for text-free results")
    parser.add_argument("--fetch", action="store_true", help="Fetch missing inputs from pinned IBM URLs")
    parser.add_argument("--smoke", action="store_true", help="Use three deterministic query IDs on the full corpus")
    args = parser.parse_args()
    cache = args.cache.resolve()
    if cache.is_relative_to(REPO):
        parser.error("--cache must be outside the project checkout")
    manifest = json.loads((HERE / "sources.json").read_text(encoding="utf-8"))
    verify_inputs(cache, manifest, args.fetch)
    summary, rows = run(cache, manifest, args.smoke)
    args.output.mkdir(parents=True, exist_ok=True)
    basename = summary["run"]
    (args.output / f"{basename}-summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n",
    )
    with (args.output / f"{basename}-ranks.jsonl").open("w", encoding="utf-8", newline="\n") as output:
        for row in rows:
            output.write(json.dumps(row, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    main()
