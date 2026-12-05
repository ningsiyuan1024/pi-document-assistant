"""Compare Chinese excerpts with and without strict checks on the public RGB passages."""
import argparse
import asyncio
import hashlib
import json
import logging
import random
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from app.config import Settings
from app.deps import build_container
from app.harness.base import Intent


SOURCE_SHA256 = "7a5c7547dcfa1b83429b53a41644453508f820f502d3817312cbf8051afb4563"


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def contains_answers(text, answers):
    text = text.lower()
    return all(any(alias.lower() in text for alias in (item if isinstance(item, list) else [item]))
               for item in answers)


async def score(container, row, arm):
    docs = [(p, False) for p in row["negative"][:3 if arm == "mixed" else 5]]
    if arm == "mixed":
        docs.extend((p, True) for p in row["positive"][:2])
    random.Random(f"rgb-order-v1/{row['id']}/{arm}").shuffle(docs)
    chunks = [{"doc_id": digest(p), "chunk_index": 0, "content": p} for p, _ in docs]
    positive_ids = {digest(p) for p, positive in docs if positive}
    agent = container.orchestrator
    reply = await agent.verifier_agent.generate_verified(
        agent.answer_agent, row["query"], chunks, rules=[], intent=Intent(),
    )
    supported = " ".join(c.snippet for c in reply.citations if c.doc_id in positive_ids)
    return {
        "id": row["id"], "arm": arm, "status": reply.verification["status"],
        "abstained": not reply.citations and not reply.verification["has_evidence"],
        "contains_gold": contains_answers(reply.content, row["answer"]),
        "positive_citations_contain_gold": contains_answers(supported, row["answer"]),
        "supplied_positives_contain_gold": contains_answers(
            " ".join(p for p, positive in docs if positive), row["answer"]),
        "citation_hashes": [c.doc_id for c in reply.citations],
    }


async def run(data_path, split, strict):
    raw = data_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != SOURCE_SHA256:
        raise ValueError("Expected zh_refine.json from RGB revision 65ec39e (see README).")
    data = sorted((json.loads(line) for line in raw.decode("utf-8").splitlines()),
                  key=lambda row: digest(f"rgb-zh-20261204/split/{row['id']}"))
    rows = data[:100] if split == "dev" else data[100:]
    settings = Settings(_env_file=None, storage_mode="memory", vector_backend="memory", pi_agent_enabled=False,
                        deepseek_api_key="", relay_api_key="", embedding_provider="hash", dept_agents_enabled=False,
                        reranker_enabled=False, strict_excerpts=strict)
    container = build_container(settings)
    details, totals = [], {}
    try:
        for arm in ("mixed", "negative"):
            scores = Counter()
            for row in rows:
                result = await score(container, row, arm)
                scores.update({k: int(v) for k, v in result.items() if isinstance(v, bool)})
                details.append(result)
            totals[arm] = dict(n=len(rows), **scores)
    finally:
        await container.pi_runtime.close()
    return {"data_sha256": SOURCE_SHA256, "split": split, "strict_excerpts": strict,
            "totals": totals, "rows": details}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--split", required=True, choices=["dev", "holdout"])
    parser.add_argument("--strict", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    report = asyncio.run(run(args.data, args.split, args.strict))
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["totals"], indent=2))
