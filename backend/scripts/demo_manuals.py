# /// script
# requires-python = ">=3.11"
# dependencies = ["beautifulsoup4", "fastapi", "httpx", "motor", "prometheus-client", "pydantic-settings", "python-multipart", "redis"]
# ///
"""运行项目的离线入库和检索，检查第一条证据的文件及正文。"""
import argparse
import asyncio
import json
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings
from app.deps import build_container


DEFAULT_CASE = Path(__file__).resolve().parents[1] / "evaluation" / "manuals" / "case.json"


async def check_manuals(case_path: Path = DEFAULT_CASE):
    case = json.loads(case_path.read_text(encoding="utf-8-sig"))
    if not case["documents"] or not case["questions"]:
        raise ValueError("案例需要至少一份文档和一道问题")
    settings = Settings(
        _env_file=None, storage_mode="memory", vector_backend="memory",
        embedding_provider="hash", reranker_enabled=False, pi_agent_enabled=False,
        deepseek_api_key="", relay_api_key="", dept_agents_enabled=False,
    )
    container = build_container(settings)
    for name in case["documents"]:
        await container.indexer.ingest(case_path.parent / name, "support")

    ok = True
    for test in case["questions"]:
        question = test["query"]
        if not all(isinstance(test[key], str) and test[key].strip() for key in ("query", "source", "evidence")):
            raise ValueError("每道题需要非空的 query、source 和 evidence")
        hits = await container.retrieval_agent.retrieve([question], ["support"], top_k=1)
        if not hits:
            print(f"{question}  未检索到证据")
            ok = False
            continue
        hit = hits[0]
        doc = await container.store.get_document(hit["doc_id"])
        source = doc["source"]["file_name"]
        print(f"{question}\n  {source}  {hit['content']}")
        if source != test["source"] or test["evidence"] not in hit["content"]:
            print(f"  未通过，预期文件 {test['source']}，预期原文 {test['evidence']}")
            ok = False
    return ok


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", type=Path, default=DEFAULT_CASE)
    args = parser.parse_args()
    sys.exit(0 if asyncio.run(check_manuals(args.case)) else 1)
