"""Run the offline document chat contract through the authenticated FastAPI routes."""

import argparse
import asyncio
import json
import re
import sys
from collections import Counter
from pathlib import Path

import httpx
from app.config import Settings
from app.main import create_app


DEFAULT_SUITE = Path(__file__).resolve().parents[1] / "evaluation" / "document_chat" / "cases.json"


def grade(turn, response, originals):
    """Check the response against the fixture and the actual indexed source chunks."""
    issues = []
    answer = response["answer"]
    citations = response["citations"]
    verdict = response["verification"]
    if "selection" in turn:
        selection = ((response.get("route") or {}).get("applicability") or {}).get("selection")
        if selection != turn["selection"]:
            issues.append(f"expected selection {turn['selection']!r}, got {selection!r}")
    expected = turn["contains"]
    if expected not in answer:
        issues.append(f"answer missing {expected!r}")
    for phrase in turn.get("forbidden", []):
        if phrase in answer:
            issues.append(f"answer contains forbidden {phrase!r}")
    if verdict.get("status") != turn["status"] or verdict.get("passed") is not False:
        issues.append(f"expected {turn['status']} with passed=false, got {verdict}")
    references = {int(n) for n in re.findall(r"\[来源(\d+)\]", answer)}
    if not turn["sources"]:
        if citations or references or verdict.get("has_evidence") is not False:
            issues.append("expected no evidence or citations")
        if "retrieved_count" in turn and response["retrieved_count"] != turn["retrieved_count"]:
            issues.append(f"expected {turn['retrieved_count']} retrieved chunks, got {response['retrieved_count']}")
        return issues
    if verdict.get("has_evidence") is not True or not citations:
        issues.append("answer missing source evidence")
    if references != set(range(1, len(citations) + 1)):
        issues.append(f"inline references {sorted(references)} do not match {len(citations)} citations")
    supported = False
    for i, citation in enumerate(citations, 1):
        key = (citation["doc_id"], citation["chunk_index"])
        origin = originals.get(key)
        if origin is None:
            issues.append(f"source {i}: unknown document/chunk {key!r}")
            continue
        name, department, text = origin
        if name not in turn["sources"] or department != citation.get("dept_id"):
            issues.append(f"source {i}: got {name} ({citation.get('dept_id')}), expected {turn['sources']}")
        snippet = citation.get("snippet")
        if not snippet or snippet not in text:
            issues.append(f"source {i}: snippet missing from {name} chunk {key[1]}")
        elif i in references and expected in snippet:
            supported = True
    if not supported:
        issues.append(f"no referenced snippet supports {expected!r}")
    return issues


async def evaluate(suite_path):
    suite = json.loads(suite_path.read_text(encoding="utf-8-sig"))
    cases = suite["cases"]
    pack_path = suite.get("pack")
    if bool(pack_path) == bool(suite.get("documents")):
        raise ValueError("the suite must specify either pack or documents")
    if not cases or any(not case["turns"] for case in cases):
        raise ValueError("the suite needs documents, cases, and turns")
    if len({case["id"] for case in cases}) != len(cases):
        raise ValueError("case IDs must be unique (each case uses its own session)")
    settings = Settings(
        _env_file=None, storage_mode="memory", vector_backend="memory", embedding_provider="hash",
        embedding_dim=128, reranker_enabled=False, deepseek_api_key="", relay_api_key="",
        pi_agent_enabled=False, dept_agents_enabled=False, dept_id="", seed_demo_users=True, log_level="ERROR",
        document_applicability_path=str(suite_path.with_name("applicability.json")),
    )
    if pack_path:
        from scripts.local_demo import create_local_app
        app = create_local_app(suite_path.parent / pack_path)
    else:
        app = create_app(settings)
    rows = []
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://offline",
    ) as client:
        container = app.state.container
        originals = {}
        for item in suite.get("documents", []):
            path = suite_path.parent / item["path"]
            await container.indexer.ingest(path, item["department"])
        for doc in await container.store.list_documents(status="active"):
            for chunk in await container.store.list_chunks_by_doc(doc["_id"]):
                originals[doc["_id"], chunk["chunk_index"]] = (doc["source"]["file_name"], doc["dept_id"], chunk["content"])
        login = await client.post("/api/v1/auth/login", json={"username": "student", "password": "student123"})
        login.raise_for_status()
        client.headers["Authorization"] = "Bearer " + login.json()["data"]["token"]
        for case in cases:
            for i, turn in enumerate(case["turns"], 1):
                request = {"query": turn["query"], "session_id": case["id"]}
                if i == 1 and case.get("department"):
                    request["dept_ids"] = [case["department"]]
                row = {"category": case["category"], "case": case["id"], "turn": i, "query": turn["query"]}
                try:
                    result = await client.post("/api/v1/chat", json=request)
                    result.raise_for_status()
                    body = result.json()
                    if body["code"] != 0:
                        raise ValueError(body["message"])
                    response = body["data"]
                    row["issues"] = grade(turn, response, originals)
                    if row["issues"]:
                        row["response"] = response
                except Exception as exc:
                    row["issues"] = [f"{type(exc).__name__}: {exc}"]
                rows.append(row)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, default=DEFAULT_SUITE)
    parser.add_argument("--report", type=Path, help="write per-turn results as UTF-8 JSON")
    args = parser.parse_args()
    rows = asyncio.run(evaluate(args.suite))
    totals = Counter(r["category"] for r in rows)
    failed = Counter(r["category"] for r in rows if r["issues"])
    for row in rows:
        if row["issues"]:
            print(f"FAIL {row['case']} turn {row['turn']} ({row['query']}): " + " | ".join(row["issues"]))
    for category, count in totals.items():
        print(f"{category}: {count - failed[category]}/{count} turns passed")
    if args.report:
        args.report.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
