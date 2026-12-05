"""Run the k6 evidence check against one Uvicorn process and an isolated MongoDB database."""
import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import sys
from uuid import uuid4
from unittest.mock import patch

import httpx
import uvicorn
from fastapi import FastAPI

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "backend"))
from app.api.router import api_router
from app.config import Settings
from app.deps import build_container
from app.storage.redis_store import MemorySessionStore
from compare_results import parse_report


async def run(args):
    run_id = "local_" + uuid4().hex
    target = args.output.resolve() / run_id
    target.mkdir(parents=True)
    token = secrets.token_urlsafe(24)
    dept = "support"
    name = "shutter.txt"
    term = "蓝色确认键"
    question = "相机如何重置快门？"
    settings = Settings(_env_file=None, storage_mode="mongo", mongodb_uri=os.environ["MONGODB_URI"],
                        mongodb_db=run_id, vector_backend="mongo", embedding_provider="hash", embedding_dim=128,
                        reranker_enabled=False, pi_agent_enabled=False, deepseek_api_key="", relay_api_key="",
                        loop_enabled=False, seed_demo_users=False, dept_id=dept, dept_agents_enabled=False,
                        internal_api_token=token, document_applicability_path="", document_policy_path="")
    # This standalone harness isolates API/Mongo work. Production Redis latency is outside its scope.
    with patch("app.deps.build_session_store", return_value=MemorySessionStore()):
        container = build_container(settings)
    await container.mongo.connect()
    try:
        source = target / name
        source.write_text("相机的快门复位操作：长按蓝色确认键五秒。", encoding="utf-8")
        await container.indexer.ingest(source, dept)
        other = target / "other.txt"
        other.write_text("相机的快门复位操作：连续按红色注销键三次。", encoding="utf-8")
        await container.indexer.ingest(other, "other")
        app = FastAPI()
        app.state.container = container
        app.include_router(api_router)
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning"))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            api = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                for _ in range(200):
                    if server.started:
                        break
                    if api.done():
                        await api
                    await asyncio.sleep(0.05)
                if not server.started:
                    raise RuntimeError("Local HTTP server did not start")
                async with httpx.AsyncClient(base_url=url, trust_env=False) as client:
                    res = await client.post("/api/v1/internal/dept/answer", headers={"X-Internal-Token": token},
                                            json={"dept_id": dept, "user_id": "loadtest", "query": question})
                    res.raise_for_status()
                    result = res.json()["data"]
                    if term not in result["answer"] or result["citations"][0]["file_name"] != name:
                        raise ValueError("Failed the warm-up answer and source check")
                report = target / "k6.json"
                env = {**os.environ, "INTERNAL_API_TOKEN": token, "BASE_URL": url, "DEPT_ID": dept, "TEST_QUERY": question,
                       "EXPECTED_ANSWER_TERM": term, "EXPECTED_SOURCE_FILE": name, "RUN_ID": run_id,
                       "VUS": str(args.vus), "DURATION": args.duration, "REQUEST_TIMEOUT": args.timeout,
                       "LOAD_EXECUTOR": "constant-vus", "TOPOLOGY": "single-process", "REPLICAS": "1",
                       "GRACEFUL_STOP": args.timeout, "DATASET_ID": "two-synthetic-docs-v1",
                       "RUNTIME_ID": "single-uvicorn-mongo-hash128-memory-session", "RESULT_FILE": str(report)}
                # Only the generated synthetic document and local scoped token are used by k6.
                with (target / "k6.log").open("wb") as log:
                    proc = await asyncio.create_subprocess_exec(args.k6, "run", "--quiet",
                        str(REPO / "loadtest" / "department-agent.js"), env=env, stdout=log, stderr=log)
                    exit_code = await proc.wait()
                _, measures = parse_report(report)
                # A timed-out client can leave an active server task. Count traces
                # after those requests have drained; client timings are already final.
                server.should_exit = True
                await api
                traces = await container.store.count("traces", {"session_id": {"$regex": "^" + run_id + "-"}})
                stats = {"k6_exit": exit_code, "metrics": vars(measures), "stored_timed_traces": traces,
                         "mongo": (await container.mongo.client.server_info())["version"],
                         "vus": args.vus, "duration": args.duration, "timeout": args.timeout,
                         "failures": measures.failures(), "source_documents": 2, "output": str(report),
                         "trace_snapshot": "after_server_drain"}
                (target / "summary.json").write_text(json.dumps(stats, indent=2) + "\n", encoding="utf-8")
                print(json.dumps(stats, indent=2), flush=True)
                return exit_code or int(bool(measures.failures()) or traces != measures.requests)
            finally:
                server.should_exit = True
                await api
    finally:
        await container.mongo.client.drop_database(run_id)
        await container.mongo.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--k6", default="k6")
    parser.add_argument("--vus", type=int, default=2)
    parser.add_argument("--duration", default="10s")
    parser.add_argument("--timeout", default="20s")
    parser.add_argument("--output", type=Path, required=True)
    logging.disable(logging.WARNING)
    raise SystemExit(asyncio.run(run(parser.parse_args())))
