"""Score automatically routed chat against policy clauses in a supplied document pack."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import unicodedata
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from scripts.local_demo import create_local_app
from app.utils.file_hash import file_hash
from wenshu import DocumentClient

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Label(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Clause(Label):
    source: Text
    quote: Text
    fact: Text


class Case(Label):
    id: Text
    question: Text
    departments: list[Text] = Field(min_length=1)
    clauses: list[Clause] = Field(default_factory=list)
    abstain: bool = False

    @model_validator(mode="after")
    def check_labels(self):
        if self.abstain == bool(self.clauses):
            raise ValueError("Supply clauses for an answer or abstain=true for an unsupported question")
        if len(set(self.departments)) != len(self.departments):
            raise ValueError("Duplicate expected department")
        if len({(c.source, normalized(c.quote)) for c in self.clauses}) != len(self.clauses):
            raise ValueError("Duplicate evidence label")
        return self


class Suite(Label):
    version: int = Field(ge=1, le=1)
    cases: list[Case] = Field(min_length=1)


def normalized(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split()).casefold()


def matches(clause: Clause, source: str, text: str) -> bool:
    return source == clause.source and normalized(clause.quote) in normalized(text)


def cited_spans(answer):
    """Bind prefix-labelled excerpts and postfix-labelled model claims to the text they cite."""
    spans = {}
    marker = r"\[来源([0-9]+)\]"
    if re.search(r"(?m)^\[来源[0-9]+\][ \t]+\S", answer):
        for match in re.finditer(r"^\[来源([0-9]+)\][ \t]*(.*?)(?=^\[来源[0-9]+\]|\r?\n[ \t]*\r?\n|\Z)",
                                 answer, re.S | re.M):
            spans.setdefault(int(match[1]), []).append(match[2])
    else:
        for line in answer.splitlines():
            start = 0
            for group in re.finditer(r"(?:\[来源[0-9]+\][ \t]*)+", line):
                text = line[start:group.start()].strip().rstrip("。！？.!?")
                claim = re.split(r"[。！？!?]|\.(?=\s)", text)[-1]
                for number in re.findall(marker, group[0]):
                    spans.setdefault(int(number), []).append(claim)
                start = group.end()
    return spans


def grade(case, reply, trace, originals):
    # Trace order is the context presented to Answer after scope/skill handling.
    ranked = trace["retrieved_chunks"][:5]
    ranks = []
    for clause in case.clauses:
        rank = next((i for i, chunk in enumerate(ranked, 1)
                     if (origin := originals.get((chunk["doc_id"], chunk["chunk_index"])))
                     and matches(clause, origin[0], chunk["content"])
                     and normalized(chunk["content"]) in normalized(origin[2])), None)
        ranks.append(rank)
    used = {int(i) for i in re.findall(r"\[来源([0-9]+)\]", reply.answer)}
    well_numbered = used == set(range(1, len(reply.citations) + 1))
    claims = cited_spans(reply.answer)
    supporting, supported = 0, set()
    for i, citation in enumerate(reply.citations, 1):
        origin = originals.get((citation.doc_id, citation.chunk_index))
        if not (i in used and origin and citation.file_name == origin[0] and citation.dept_id == origin[1]
                and citation.snippet.strip() and normalized(citation.snippet) in normalized(origin[2])):
            continue
        labels = {j for j, c in enumerate(case.clauses) if matches(c, citation.file_name, citation.snippet)
                  and any(normalized(c.fact) in normalized(claim) for claim in claims.get(i, []))}
        if labels:
            supporting += 1
            supported.update(labels)
    route = (reply.route or {}).get("dept_ids") or []
    facts = {j for j, c in enumerate(case.clauses) if normalized(c.fact) in normalized(reply.answer)}
    if case.abstain:
        task_ok = (reply.verification.status == "unverified" and not reply.verification.has_evidence
                   and not reply.citations and not used and not reply.verification.passed
                   and reply.answer.strip().rstrip("。") in {
                       "现有文档未提供明确答案", "现有文档未提供与问题主题相符的原文",
                       "现有文档未提供所问联系方式", "现有文档未提供与所给条件及问题匹配的制度依据",
                       "当前可用文档中没有与所给条件匹配的资料"})
    else:
        task_ok = (well_numbered and reply.verification.has_evidence
                   and reply.verification.status in {"passed", "extractive", "unverified"}
                   and len(facts & supported) == len(case.clauses) and supporting == len(reply.citations))
    return {"route": route, "route_exact": set(route) == set(case.departments), "clause_ranks": ranks,
            "facts_with_cited_clause": len(facts & supported), "supporting_citations": supporting,
            "citation_count": len(reply.citations), "answer_contract_passed": task_ok,
            "answer": reply.answer, "status": reply.verification.status,
            "citations": [{"source": c.file_name, "chunk_index": c.chunk_index, "snippet": c.snippet}
                          for c in reply.citations]}


def summarize(rows):
    answerable = [r for r in rows if r["gold_clause_count"]]
    unanswerable = [r for r in rows if not r["gold_clause_count"]]
    def mean(values):
        return round(sum(values) / len(values), 6) if values else None

    total_citations = sum(r.get("citation_count", 0) for r in rows)
    return {
        "questions": len(rows), "request_errors": sum("error" in r for r in rows),
        "routed_exactly": sum(r.get("route_exact", False) for r in rows),
        "answerable_questions": len(answerable), "unsupported_questions": len(unanswerable),
        "mean_clause_recall_at_5": mean([
            sum(rank is not None for rank in r.get("clause_ranks", [])) / r["gold_clause_count"] for r in answerable]),
        "clause_mrr_at_5": mean([max((1 / rank for rank in r.get("clause_ranks", []) if rank), default=0)
                                 for r in answerable]),
        "correctly_abstained": sum(r.get("answer_contract_passed", False) for r in unanswerable),
        "answer_contract_passed": sum(r.get("answer_contract_passed", False) for r in rows),
        "supporting_citations": sum(r.get("supporting_citations", 0) for r in rows), "citations": total_citations,
    }


async def run(pack, questions):
    raw = questions.read_bytes()
    suite = Suite.model_validate_json(raw)
    if len({c.id for c in suite.cases}) != len(suite.cases):
        raise ValueError("Duplicate case ID")
    app = create_local_app(pack)
    rows = []
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://offline/", trust_env=False,
    ) as http:
        store = app.state.container.store
        docs = await store.list_documents(status="active")
        originals = {}
        hashes = {}
        for doc in docs:
            name = doc["source"]["file_name"]
            source = (pack / name).resolve()
            if pack.resolve() not in source.parents or not source.is_file():
                raise ValueError(f"Indexed source missing from pack: {name}")
            hashes[name] = file_hash(source)
            if hashes[name] != doc["source"]["file_hash"]:
                raise ValueError(f"Source bytes differ from the active version: {name}")
            for chunk in await store.list_chunks_by_doc(doc["_id"]):
                originals[(doc["_id"], chunk["chunk_index"])] = (doc["source"]["file_name"], doc["dept_id"], chunk["content"])
        departments = {doc["dept_id"] for doc in docs}
        for case in suite.cases:
            if set(case.departments) - departments:
                raise ValueError(f"{case.id}: expected department missing from corpus")
            for c in case.clauses:
                if not any(matches(c, source, text) for source, _, text in originals.values()):
                    raise ValueError(f"{case.id}: gold quote missing from indexed source {c.source}")
        login = await http.post("api/v1/auth/login", json={"username": "student", "password": "student123"})
        login.raise_for_status()
        http.headers["Authorization"] = "Bearer " + login.json()["data"]["token"]
        client = DocumentClient(http)
        for case in suite.cases:
            row = {"id": case.id, "gold_clause_count": len(case.clauses)}
            try:
                reply = await client.ask(case.question, session_id=str(uuid4()))
                trace = await store.get("traces", reply.trace_id)
                if not trace or trace.get("user_query") != case.question:
                    raise ValueError("Missing trace for this exact request")
                row.update(grade(case, reply, trace, originals))
            except Exception as exc:
                row["error"] = f"{type(exc).__name__}: {exc}"
            rows.append(row)
    return {"format": 2, "runtime": "offline authenticated chat, hash embeddings, no external model",
            "source_hashes": hashes,
            "questions_sha256": hashlib.sha256(raw).hexdigest(), "documents": len(docs),
            "indexed_chunks": len(originals), "summary": summarize(rows), "rows": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pack", required=True, type=Path)
    parser.add_argument("--questions", required=True, type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    report = asyncio.run(run(args.pack, args.questions))
    if args.report:
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    result = report["summary"]
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["request_errors"]:
        return 2
    return int(result["answer_contract_passed"] != result["questions"] or result["routed_exactly"] != result["questions"])


if __name__ == "__main__":
    raise SystemExit(main())
