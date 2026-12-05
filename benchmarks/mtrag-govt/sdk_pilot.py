"""Measure citation recall through document import and the public SDK over loopback HTTP."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import socket
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import httpx
import uvicorn

from benchmark import (
    ABSENT_QUERY, HERE, QUERY_FILES, REPO, corpus_rows, digest, document_id, first_rank,
    load_answerability, load_qrels, load_queries, summarize, verify_inputs,
)
from scripts.local_demo import create_local_app
from wenshu import DocumentClient


DOCUMENT_COUNT = 1000
HASH_DIMENSION = 256
SELECTION_NAMESPACE = "mtrag-govt-sdk-v1/"
COLLECTION = "support"
KNOWN_STATUSES = {"passed", "failed", "extractive", "unverified", "clarification"}


def prepare_sample(source: Path, destination: Path) -> list[str]:
    ids = [row["document_id"] for row in corpus_rows(source)]
    if len(set(ids)) != len(ids) or len(ids) < DOCUMENT_COUNT:
        raise ValueError("Expected unique source IDs for all documents")
    sample = sorted(ids, key=lambda key: (hashlib.sha256((SELECTION_NAMESPACE + key).encode()).digest(), key))[
        :DOCUMENT_COUNT
    ]
    sample_ids = set(sample)
    for row in corpus_rows(source):
        source_id = row["document_id"]
        if source_id not in sample_ids:
            continue
        if not re.fullmatch(r"[0-9a-f]+", source_id):
            raise ValueError("Unexpected Govt source ID format")
        title = row["title"] or ""
        text = f"{title}\n\n{row['text']}" if title else row["text"]
        (destination / f"{source_id}.txt").write_text(text, encoding="utf-8", newline="\n")
    return sample


def source_id(file_name: str, sample: set[str]) -> str | None:
    stem, suffix = os.path.splitext(file_name)
    return stem if suffix == ".txt" and stem in sample else None


def api_data(response: httpx.Response):
    response.raise_for_status()
    envelope = response.json()
    if envelope["code"] != 0:
        raise ValueError("Public API returned an application error")
    return envelope["data"]


async def login(http: httpx.AsyncClient, username: str, password: str) -> dict[str, str]:
    data = api_data(await http.post("api/v1/auth/login", json={"username": username, "password": password}))
    return {"Authorization": f"Bearer {data['token']}"}


def citations_for(reply, sample: set[str]) -> tuple[list[str], int]:
    sources = {}
    outside_sample = 0
    for citation in reply.citations:
        parent = source_id(citation.file_name, sample)
        if parent is None or citation.dept_id != COLLECTION:
            outside_sample += 1
        else:
            sources[parent] = None
    return list(sources), outside_sample


def summarize_sdk(rows: list[dict]) -> dict:
    covered = [row for row in rows if row["positive_documents"]]
    answered = [row for row in rows if row["outcome"] == "response"]
    statuses = Counter(row["verification_status"] for row in answered)
    return {
        "query_requests": len(rows),
        "successful_requests": len(answered),
        "request_errors": len(rows) - len(answered),
        "queries_with_citations": sum(bool(row["cited_documents"]) for row in rows),
        "out_of_collection_citations": sum(row["out_of_collection_citations"] for row in rows),
        "verification_statuses": dict(sorted(statuses.items())),
        "covered_query_citation_metrics": summarize(covered, "positive_documents"),
    }


async def wait_until_started(server: uvicorn.Server, task: asyncio.Task) -> None:
    async with asyncio.timeout(1200):
        while not server.started:
            if task.done():
                await task
                raise RuntimeError("Local app exited before completing import")
            await asyncio.sleep(0.2)


async def evaluate_sdk(directory: Path, sample: set[str], cache: Path) -> tuple[dict, list[dict]]:
    qrels, _ = load_qrels(cache / "qrels-dev.tsv")
    answers = load_answerability(cache / "generation-reference.jsonl")
    full_positive_docs = {qid: {document_id(pid) for pid in passages} for qid, passages in qrels.items()}
    in_slice_positives = {qid: parents & sample for qid, parents in full_positive_docs.items()}
    queries = {name: load_queries(cache / file) for name, file in QUERY_FILES.items()}
    if any(set(data) != qrels.keys() for data in queries.values()):
        raise ValueError("The pilot query IDs must match the pinned official positive qrels")

    os.environ["EMBEDDING_DIM"] = str(HASH_DIMENSION)
    app = create_local_app(directory)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", log_level="warning", access_log=False))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            print(f"Importing {len(sample)} official source documents", flush=True)
            await wait_until_started(server, task)
            base_url = f"http://127.0.0.1:{port}/"
            async with httpx.AsyncClient(base_url=base_url, trust_env=False, timeout=60) as http:
                # The local launcher enables its documented demo credentials on this loopback-only app.
                readiness = await http.get("readyz")
                readiness.raise_for_status()
                staff = await login(http, "admin", "admin123")
                docs = api_data(await http.get(
                    "api/v1/documents", headers=staff, params={"status": "active", "dept_id": COLLECTION},
                ))
                active = {source_id(row["source"]["file_name"], sample) for row in docs}
                if len(docs) != len(sample) or active != sample:
                    raise ValueError("The public documents endpoint does not match the 1,000-doc allowlist")
                chunk_count = sum(row["chunk_count"] for row in docs)

                unauthenticated = await http.post("api/v1/chat", json={"query": ABSENT_QUERY})
                if unauthenticated.status_code != 401:
                    raise ValueError("Unauthenticated chat unexpectedly reached the SDK endpoint")
                http.headers.update(await login(http, "student", "student123"))
                sdk = DocumentClient(http)
                absent = await sdk.ask(ABSENT_QUERY, collections=[COLLECTION])
                absent_documents, absent_outside = citations_for(absent, sample)
                variants = {}
                print(f"Verified {len(docs)} active documents / {chunk_count:,} chunks through HTTP", flush=True)
                for name, data in queries.items():
                    rows = []
                    started = time.perf_counter()
                    for position, qid in enumerate(sorted(data), 1):
                        positives = in_slice_positives[qid]
                        cited, outside, status, outcome = [], 0, None, "response"
                        try:
                            reply = await sdk.ask(data[qid], collections=[COLLECTION])
                            cited, outside = citations_for(reply, sample)
                            value = reply.verification.status
                            status = value if value in KNOWN_STATUSES else "other_status"
                        except (httpx.HTTPError, RuntimeError) as error:
                            outcome = type(error).__name__
                        ranks = {parent: rank for rank, parent in enumerate(cited, 1)}
                        expected = [{"id": parent, "rank": ranks.get(parent)} for parent in sorted(positives)]
                        rows.append({
                            "variant": name,
                            "query_id": qid,
                            "answerability": answers[qid],
                            "full_source_label_count": len(full_positive_docs[qid]),
                            "positive_documents": expected,
                            "first_source_citation_rank": first_rank(expected),
                            "cited_documents": cited,
                            "out_of_collection_citations": outside,
                            "verification_status": status,
                            "outcome": outcome,
                        })
                        if position % 20 == 0 or position == len(data):
                            print(f"{name} {position}/{len(data)} requests in {time.perf_counter() - started:.1f}s",
                                  file=sys.stderr, flush=True)
                    variants[name] = rows
        finally:
            server.should_exit = True
            await task

    summary = {
        "source_documents_active_http": len(docs),
        "ingested_runtime_chunks_http": chunk_count,
        "collection_id": COLLECTION,
        "embedding_provider": "hash",
        "embedding_dimension": HASH_DIMENSION,
        "source_ids_sha256": hashlib.sha256(("\n".join(sorted(sample)) + "\n").encode()).hexdigest(),
        "sample_order": "sha256(namespace + document_id), document_id tiebreaker",
        "sample_namespace": SELECTION_NAMESPACE,
        "queries_with_all_labelled_sources_present": sum(ids <= sample for ids in full_positive_docs.values()),
        "queries_with_any_labelled_source_present": sum(bool(ids) for ids in in_slice_positives.values()),
        "queries_with_no_labelled_source_present": sum(not ids for ids in in_slice_positives.values()),
        "unauthenticated_chat_status": unauthenticated.status_code,
        "out_of_vocabulary_query": {"cited_documents": absent_documents, "out_of_collection_citations": absent_outside},
        "variants": {mode: summarize_sdk(rows) for mode, rows in variants.items()},
    }
    return summary, [row for rows in variants.values() for row in rows]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True, help="Existing external IBM data directory")
    parser.add_argument("--output", type=Path, required=True, help="Directory for text-free pilot results")
    args = parser.parse_args()
    cache = args.cache.resolve()
    if cache.is_relative_to(REPO):
        parser.error("--cache must be outside the project checkout")
    manifest = json.loads((HERE / "sources.json").read_text(encoding="utf-8"))
    verify_inputs(cache, manifest, fetch=False)
    bm25_sha = digest(REPO / "backend/app/retrieval/bm25.py")
    with tempfile.TemporaryDirectory(prefix="sdk-pilot-", dir=cache) as folder:
        directory = Path(folder)
        sample = prepare_sample(cache / "govt-document.jsonl.zip", directory)
        summary, rows = asyncio.run(evaluate_sdk(directory, set(sample), cache))
    summary.update(upstream_revision=manifest["revision"], bm25_file_sha256=bm25_sha)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "sdk-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n")
    (args.output / "sdk-documents.txt").write_text("\n".join(sorted(sample)) + "\n", encoding="utf-8", newline="\n")
    with (args.output / "sdk-ranks.jsonl").open("w", encoding="utf-8", newline="\n") as output:
        for row in rows:
            output.write(json.dumps(row, separators=(",", ":")) + "\n")
    if any(variant["request_errors"] or variant["out_of_collection_citations"] for variant in summary["variants"].values()):
        raise SystemExit("Pilot recorded request errors or out-of-collection citations. Inspect the summaries.")


if __name__ == "__main__":
    main()
