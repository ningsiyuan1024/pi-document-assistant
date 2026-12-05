"""Compare retrieval stages on the same authenticated campus chat fixture."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import sys
from uuid import uuid4

import httpx

DIRECTORY = Path(__file__).resolve().parent
sys.path.insert(0, str(DIRECTORY.parents[1] / "backend"))

from scripts.evaluate_policy import Suite, grade, matches, summarize
from scripts.local_demo import create_local_app
from wenshu import DocumentClient


class NoLexicalCandidates:
    def search(self, *args, **kwargs):
        return []


class NoVectorCandidates:
    async def search(self, *args, **kwargs):
        return []


class KeepCandidateOrder:
    async def rerank(self, query, candidates, top_k):
        return candidates[:top_k]


async def evaluate(pack: Path, questions: Path) -> dict:
    raw = questions.read_bytes()
    suite = Suite.model_validate_json(raw)
    if len({case.id for case in suite.cases}) != len(suite.cases):
        raise ValueError("Duplicate case ID")
    app = create_local_app(pack)
    report = {
        "format": 1,
        "runtime": "offline authenticated chat, hash embeddings, heuristic rerank, active fact-plane in all stages",
        "questions_sha256": hashlib.sha256(raw).hexdigest(),
        "stages": {},
    }
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://offline/", trust_env=False,
    ) as http:
        container = app.state.container
        store = container.store
        docs = await store.list_documents(status="active")
        originals = {
            (doc["_id"], chunk["chunk_index"]): (doc["source"]["file_name"], doc["dept_id"], chunk["content"])
            for doc in docs for chunk in await store.list_chunks_by_doc(doc["_id"])
        }
        report["documents"] = len(docs)
        report["indexed_chunks"] = len(originals)
        departments = {doc["dept_id"] for doc in docs}
        for case in suite.cases:
            if set(case.departments) - departments:
                raise ValueError(f"{case.id}: expected department missing from corpus")
            for clause in case.clauses:
                if not any(matches(clause, source, text) for source, _, text in originals.values()):
                    raise ValueError(f"{case.id}: gold quote missing from indexed source {clause.source}")

        login = await http.post("api/v1/auth/login", json={"username": "student", "password": "student123"})
        login.raise_for_status()
        http.headers["Authorization"] = "Bearer " + login.json()["data"]["token"]
        client = DocumentClient(http)
        hybrid = container.retrieval_agent.hybrid
        lexical, vectors, reranker = hybrid.bm25, hybrid.vector_store, hybrid.reranker
        keep_order = KeepCandidateOrder()
        stages = [
            ("lexical_only", lexical, NoVectorCandidates(), keep_order),
            ("vector_only_hash", NoLexicalCandidates(), vectors, keep_order),
            ("rrf", lexical, vectors, keep_order),
            ("rerank_and_fact_plane", lexical, vectors, reranker),
        ]
        rows_by_stage = {name: [] for name, *_ in stages}
        # Keep requests paired by case and vary stage order without changing the fixture.
        for case_index, case in enumerate(suite.cases):
            offset = case_index % len(stages)
            for name, stage_lexical, stage_vectors, stage_reranker in stages[offset:] + stages[:offset]:
                hybrid.bm25, hybrid.vector_store, hybrid.reranker = stage_lexical, stage_vectors, stage_reranker
                row = {"id": case.id, "gold_clause_count": len(case.clauses)}
                try:
                    reply = await client.ask(case.question, session_id=str(uuid4()))
                    trace = await store.get("traces", reply.trace_id)
                    if not trace or trace.get("user_query") != case.question:
                        raise ValueError("Missing trace for this exact request")
                    row.update(grade(case, reply, trace, originals))
                    row["retrieved"] = [
                        {"source": originals[(chunk["doc_id"], chunk["chunk_index"])][0],
                         "chunk_index": chunk["chunk_index"]}
                        for chunk in trace["retrieved_chunks"][:5]
                    ]
                except Exception as exc:
                    row["error"] = f"{type(exc).__name__}: {exc}"
                rows_by_stage[name].append(row)
        for name, rows in rows_by_stage.items():
            report["stages"][name] = {"summary": summarize(rows), "rows": rows}
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pack", type=Path, default=DIRECTORY / "pack")
    parser.add_argument("--questions", type=Path, default=DIRECTORY / "questions.json")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    report = asyncio.run(evaluate(args.pack, args.questions))
    if args.report:
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {name: stage["summary"] for name, stage in report["stages"].items()}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 2 if any(stage["request_errors"] for stage in summary.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
