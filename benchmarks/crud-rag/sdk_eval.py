"""Offline, source-level evaluation of the normal document SDK and a collection isolation control.

Run from a checkout with the backend dependencies installed:
  python benchmarks/crud-rag/sdk_eval.py --split /data/split_merged.json --output /tmp/sdk.json
--backend /other/checkout/backend evaluates a second implementation with the same protocol.
--embedding-directory /models/bge-small-zh-v1.5 uses the SDK's optional local ONNX backend.

Event hashes keep all rows from one news event in the same partition. A 25% event
development bucket is fixed before sampling. The citation pool includes the sources for
both partitions plus deterministically selected distractors. Scores count distinct source
documents in SDK citations and in answer reference markers. They do not assess answer
correctness or retrieval from the original 80,000+ document archive. Isolation controls
are an independent two-collection synthetic fixture; their results are reported separately.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path

import httpx
from corpus import REVISION, SPLIT_SHA256, questions

HERE = Path(__file__).resolve().parent
NEWS = "news"
MARKERS = {"dept_jwc": "JW-38471", "dept_cwc": "CW-62749"}
CONTROL_QUESTION = "年度办理回执编号是什么？"


def digest(text):
    return sha256(text.encode("utf-8")).hexdigest()


def json_digest(value):
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False))


@dataclass(frozen=True)
class Case:
    qid: str
    question: str
    event_hash: str
    partition: str
    size: int
    gold: frozenset[str]


def sample(path, per_group, distractors):
    documents, groups = {}, defaultdict(list)
    for row in questions(path):
        gold = set()
        for source in row["sources"]:
            body = source.strip()
            source_id = digest(body)
            documents[source_id] = body
            gold.add(source_id)
        qid = digest("sdk-crud-qa.v1/" + row["question"])
        event_hash = digest("crud-topic-v1:" + row["event"])
        partition = "dev" if int(event_hash[:8], 16) % 4 == 0 else "holdout"
        case = Case(qid, row["question"], event_hash, partition, row["source_count"], frozenset(gold))
        groups[partition, case.size].append(case)

    if len(groups) != 6 or any(len(group) < per_group for group in groups.values()):
        raise ValueError("Requested more cases than available in a stratum")
    cases = [case for key in sorted(groups) for case in sorted(groups[key], key=lambda c: c.qid)[:per_group]]
    required = {source for c in cases for source in c.gold}
    extra = sorted(documents.keys() - required, key=lambda source: digest("sdk-crud-corpus.v1/" + source))
    if distractors > len(extra):
        raise ValueError("Requested more distinct distractors than available")
    corpus = {source: documents[source] for source in sorted(required.union(extra[:distractors]))}
    return corpus, cases


def materialize(directory, library):
    groups = [NEWS, *MARKERS]
    for group in groups:
        (directory / group).mkdir()
    manifest = {
        "version": 1,
        "name": "CRUD-RAG SDK pilot",
        "collections": [{"id": group, "directories": [group]} for group in groups],
    }
    (directory / "document-pack.json").write_text(json.dumps(manifest), encoding="utf8")
    for key, text in library.items():
        (directory / NEWS / (key + ".txt")).write_bytes(text.encode("utf8"))
    for dept, marker in MARKERS.items():
        (directory / dept / "receipt.txt").write_text(
            "本部门的年度办理回执编号为 " + marker + "。", encoding="utf8"
        )


async def login(http, user):
    password = "student123" if user == "student" else "admin123"
    response = await http.post("/api/v1/auth/login", json={"username": user, "password": password})
    response.raise_for_status()
    http.headers["Authorization"] = "Bearer " + response.json()["data"]["token"]


async def scoped_checks(sdk, http):
    results = []
    sessions = {}
    for dept, other in (("dept_jwc", "dept_cwc"), ("dept_cwc", "dept_jwc")):
        await login(http, dept.removeprefix("dept_") + "_admin")
        for name, scope, expected in [
            ("default", None, 200),
            ("own", [dept], 200),
            ("other", [other], 403),
            ("mixed", [dept, other], 403),
            ("global", ["dept_all"], 403),
        ]:
            try:
                reply = await sdk.ask(CONTROL_QUESTION, collections=scope)
                valid = (
                    MARKERS[dept] in reply.answer
                    and MARKERS[other] not in reply.answer
                    and bool(reply.citations)
                    and all(c.dept_id == dept and MARKERS[other] not in c.snippet for c in reply.citations)
                )
                sessions[dept] = reply.session_id
                status = 200
            except httpx.HTTPStatusError as exc:
                status, valid = exc.response.status_code, False
            results.append(
                {
                    "user_scope": dept,
                    "request": name,
                    "expected_http": expected,
                    "http": status,
                    "passed": status == expected and (expected != 200 or valid),
                }
            )

    for dept, other in (("dept_jwc", "dept_cwc"), ("dept_cwc", "dept_jwc")):
        await login(http, dept.removeprefix("dept_") + "_admin")
        status = None
        if other in sessions:
            try:
                await sdk.ask(CONTROL_QUESTION, session_id=sessions[other], collections=[dept])
                status = 200
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
        results.append(
            {
                "user_scope": dept,
                "request": "other_user_session",
                "expected_http": 404,
                "http": status,
                "passed": status == 404,
            }
        )

    await login(http, "student")
    reply = await sdk.ask(CONTROL_QUESTION, collections=list(MARKERS))
    actual = {c.dept_id for c in reply.citations}
    results.append(
        {
            "user_scope": "unrestricted_reader",
            "request": "both",
            "http": 200,
            "received_collections": sorted(actual),
            "passed": actual == set(MARKERS) and all(marker in reply.answer for marker in MARKERS.values()),
        }
    )
    return results


def backend_hash(backend):
    files = [backend / "scripts/local_demo.py"]
    for name in ("app", "wenshu"):
        files.extend((backend / name).rglob("*.py"))
    return json_digest(
        [(p.relative_to(backend).as_posix(), sha256(p.read_bytes()).hexdigest()) for p in sorted(files)]
    )


def file_sha(path):
    with path.open("rb") as handle:
        hasher = sha256()
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


async def evaluate_question(case, sdk, indexed):
    cited, inline = set(), set()
    outside, invalid = 0, 0
    error = status = None
    try:
        reply = await sdk.ask(case.question, collections=[NEWS])
        status = reply.verification.status
        positions = {int(n) for n in re.findall(r"\[来源(\d+)\]", reply.answer)}
        invalid = sum(not 1 <= pos <= len(reply.citations) for pos in positions)
        for pos, citation in enumerate(reply.citations, 1):
            source = indexed.get(citation.doc_id)
            if citation.dept_id != NEWS or source is None or Path(citation.file_name).stem != source:
                outside += 1
                continue
            cited.add(source)
            if pos in positions:
                inline.add(source)
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        error = type(exc).__name__
        if isinstance(exc, httpx.HTTPStatusError):
            error += f" {exc.response.status_code}"
    return {
        "qid": case.qid,
        "type": case.size,
        "event_hash": case.event_hash,
        "partition": case.partition,
        "gold": sorted(case.gold),
        "cited": sorted(cited),
        "missing": sorted(case.gold - cited),
        "hit_n": len(cited & case.gold),
        "inline_hit_n": len(inline & case.gold),
        "gold_n": len(case.gold),
        "outside_scope": outside,
        "invalid_inline": invalid,
        "status": status,
        "error": error,
    }


async def evaluate(args):
    from scripts.local_demo import create_local_app
    from wenshu import DocumentClient

    library, all_cases = sample(args.split, args.per_group, args.distractors)
    cases = [case for case in all_cases if args.partition in ("both", case.partition)]
    implementation = backend_hash(args.backend)
    evaluator_sha = file_sha(Path(__file__))
    profile = {"provider": "hash", "dimension": 256}
    app_options = {}
    if args.embedding_directory:
        app_options["embedding_directory"] = args.embedding_directory
        profile = {
            "provider": "bge_onnx",
            "dimension": 512,
            "artifacts": {
                name: file_sha(args.embedding_directory / name) for name in ("model.onnx", "tokenizer.json")
            },
            "onnxruntime": version("onnxruntime"),
            "tokenizers": version("tokenizers"),
        }
    rows = []
    with tempfile.TemporaryDirectory(prefix="crud-sdk-") as temp:
        materialize(Path(temp), library)
        app = create_local_app(Path(temp), **app_options)
        print(f"Indexing {len(library)} news articles and two collection controls", file=sys.stderr, flush=True)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://sdk.local", trust_env=False
            ) as http,
        ):
            sdk = DocumentClient(http)
            print("Index ready; checking collection scopes", file=sys.stderr, flush=True)
            isolation = await scoped_checks(sdk, http)
            await login(http, "admin")
            inventory = await http.get("/api/v1/documents", params={"dept_id": NEWS, "status": "active"})
            inventory.raise_for_status()
            indexed = {
                item["_id"]: Path(item["source"]["file_name"]).stem for item in inventory.json()["data"]
            }
            if set(indexed.values()) != set(library) or len(indexed) != len(library):
                raise ValueError("Imported active SDK document inventory differs from the declared corpus")
            await login(http, "student")
            for idx, case in enumerate(cases, 1):
                rows.append(await evaluate_question(case, sdk, indexed))
                if idx % 25 == 0:
                    print(f"{idx}/{len(cases)} evaluated", file=sys.stderr, flush=True)

    summary = []
    for partition in sorted({r["partition"] for r in rows}):
        for size in (1, 2, 3):
            group = [r for r in rows if r["type"] == size and r["partition"] == partition]
            summary.append(
                {
                    "partition": partition,
                    "type": size,
                    "questions": len(group),
                    "no_citations": sum(not r["cited"] for r in group),
                    "all_sources": sum(r["hit_n"] == r["gold_n"] for r in group),
                    "any_source": sum(r["hit_n"] > 0 for r in group),
                    "all_inline_sources": sum(r["inline_hit_n"] == r["gold_n"] for r in group),
                    "cited_gold_sources": sum(r["hit_n"] for r in group),
                    "gold_sources": sum(r["gold_n"] for r in group),
                    "errors": sum(r["error"] is not None for r in group),
                }
            )
    if implementation != backend_hash(args.backend):
        raise RuntimeError("Backend source changed during the run. Repeat with a stable checkout.")
    report = {
        "protocol": "crud-sdk-citations-v1",
        "upstream_revision": REVISION,
        "split_sha256": SPLIT_SHA256,
        "implementation_sha256": implementation,
        "evaluator_sha256": evaluator_sha,
        "python": sys.version.split()[0],
        "jieba": version("jieba"),
        "embedding": profile,
        "per_type_per_partition": args.per_group,
        "extra_non_gold_documents": args.distractors,
        "corpus_count": len(library),
        "source_ids_sha256": json_digest(list(library)),
        "selected_qids_sha256": json_digest([c.qid for c in all_cases]),
        "summary": summary,
        "collection_controls": isolation,
        "rows": rows,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    print(json.dumps(summary), flush=True)
    return any(not check["passed"] for check in isolation) or any(
        r["error"] or r["outside_scope"] or r["invalid_inline"] for r in rows
    )


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--split", type=Path, required=True, help="Official data/crud_split/split_merged.json"
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--backend", type=Path, default=HERE.parents[1] / "backend")
    parser.add_argument(
        "--embedding-directory", type=Path, help="Local BGE-small-zh-v1.5 model.onnx and tokenizer.json"
    )
    parser.add_argument("--partition", choices=("dev", "holdout", "both"), default="both")
    parser.add_argument(
        "--per-group", type=int, default=10, help="Questions per task type per event partition"
    )
    parser.add_argument(
        "--distractors", type=int, default=200, help="Additional distinct non-gold source documents"
    )
    args = parser.parse_args()
    args.backend = args.backend.resolve()
    if args.per_group < 1 or args.distractors < 0 or not (args.backend / "scripts/local_demo.py").is_file():
        parser.error("Invalid backend path, per-group count or distractor count")
    sys.path.insert(0, str(args.backend))
    os.environ["EMBEDDING_DIM"] = "256"
    logging.disable(logging.WARNING)
    return int(asyncio.run(evaluate(args)))


if __name__ == "__main__":
    raise SystemExit(main())
