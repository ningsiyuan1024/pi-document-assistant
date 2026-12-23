"""Offline HTTP contract for the compiled Node service and real pi Agent loop."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from app.api.router import api_router
from app.deps import build_container
from app.harness.work import WorkAgent


pytestmark = pytest.mark.skipif(
    os.getenv("RUN_PI_RUNTIME_CONTRACT") != "1",
    reason="build services/pi-agent and set RUN_PI_RUNTIME_CONTRACT=1 to start the local runtime",
)

TOKEN = "offline-contract-token"
MODEL = "offline-contract-model"
QUESTION = "验收相机使用什么电池？"
SOURCE = "验收相机的原配电池型号是 Cell-14。"
ANSWER = "验收相机使用 Cell-14。[来源1]"


def stream_chunk(delta: dict, finish: str | None = None) -> str:
    packet = {
        "id": "offline-contract", "object": "chat.completion.chunk", "created": 0, "model": MODEL,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return "data: " + json.dumps(packet, ensure_ascii=False) + "\n\n"


class LocalModel:
    def __init__(self):
        self.requests: list[tuple[str, dict]] = []
        self.invalid_rewrite = False
        self.stalled = asyncio.Event()
        self.stalled_closed = asyncio.Event()

    async def complete(self, request: Request):
        assert request.headers.get("Authorization") == "Bearer offline-model-key"
        body = await request.json()
        assert body["model"] == MODEL and body["stream"] is True
        messages = body["messages"]
        system = messages[0]["content"]
        role, output = self.response(system, messages[-1]["role"])
        self.requests.append((role, body))
        return StreamingResponse(self.generate(role, output), media_type="text/event-stream")

    def response(self, system, last_role):
        if "意图识别" in system:
            return "intent", json.dumps({
                "type": "regulation_consult", "depts": ["support"], "user_role": "reader",
                "entities": {}, "needs_cross_dept": False, "confidence": 0.96,
            })
        if "查询改写" in system:
            if self.invalid_rewrite:
                return "bad_json", "format failure"
            return "rewrite", '```json\n{"queries":["验收相机 原配电池型号"]}\n```'
        if "文档助手" in system:
            return "answer", ANSWER
        if "答案校验" in system:
            return "verify", '{"passed":true,"score":0.97,"issues":[]}'
        if "Loop 反思" in system:
            return "reflect", '{"root_causes":{"contract_model":1},"suggestions":[]}'
        if "拟定待办" in system:
            return "work_plan", '{"title":"电池检查","steps":["核对 Cell-14 电池"]}'
        if system == "contract-tools":
            return ("tool_result", '{"department":"support"}') if last_role == "tool" else ("tool_call", "")
        if system == "contract-broken-stream":
            return "broken_stream", "Discard this partial output"
        if system == "contract-ready":
            return "ready", "Ready."
        if system == "contract-timeout":
            return "timeout", "Discard this stalled output"
        raise AssertionError(f"Unexpected model request {system!r}")

    async def generate(self, role, output):
        if role == "tool_call":
            yield stream_chunk({"role": "assistant", "content": "Draft {discard: true}."})
            yield stream_chunk({"tool_calls": [{
                "index": 0, "id": "call_department", "type": "function",
                "function": {"name": "list_departments", "arguments": "{}"},
            }]})
            yield stream_chunk({}, "tool_calls")
        else:
            midpoint = len(output) // 2
            yield stream_chunk({"role": "assistant", "content": output[:midpoint]})
            yield stream_chunk({"content": output[midpoint:]})
            if role == "broken_stream":
                yield 'data: {"error":{"message":"synthetic streaming error"}}\n\n'
                return
            if role == "timeout":
                self.stalled.set()
                try:
                    await asyncio.sleep(15)
                finally:
                    self.stalled_closed.set()
                return
            yield stream_chunk({}, "stop")
        yield "data: [DONE]\n\n"


@pytest.fixture
async def live_runtime(settings, monkeypatch, tmp_path):
    repo = Path(__file__).resolve().parents[2]
    service = repo / "services" / "pi-agent"
    node = shutil.which("node")
    assert node and (service / "dist" / "index.js").is_file(), "Run npm ci and npm run build in services/pi-agent"
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")

    with socket.socket() as listener, socket.socket() as node_port:
        listener.bind(("127.0.0.1", 0))
        node_port.bind(("127.0.0.1", 0))
        model_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        port = node_port.getsockname()[1]
        node_port.close()
        runtime_url = f"http://127.0.0.1:{port}"
        container = build_container(settings.model_copy(update={
            "pi_agent_enabled": True, "pi_agent_url": runtime_url, "internal_api_token": TOKEN,
            "pi_runtime_timeout_intent": 8.0, "document_applicability_path": "",
            "document_policy_path": "",
        }))
        await container.store.upsert_department({"_id": "support", "name": "技术支持"})
        manual = tmp_path / "camera.txt"
        manual.write_text(SOURCE, encoding="utf-8")
        await container.indexer.ingest(manual, "support")

        model = LocalModel()
        app = FastAPI()
        app.state.container = container
        app.include_router(api_router)
        app.post("/local-model/v1/chat/completions")(model.complete)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off", ws="none"))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        process = None
        try:
            for _ in range(200):
                if server.started:
                    break
                await asyncio.sleep(0.025)
            else:
                raise RuntimeError("Local model fixture did not start")

            env = {
                **os.environ,
                "HOST": "127.0.0.1", "PORT": str(port), "BACKEND_URL": model_url,
                "INTERNAL_API_TOKEN": TOKEN, "DEEPSEEK_API_KEY": "offline-model-key",
                "DEEPSEEK_MODEL": MODEL, "DEEPSEEK_BASE_URL": model_url + "/local-model/v1",
                "RELAY_API_KEY": "", "RELAY_BASE_URL": model_url + "/never-used",
                "NO_PROXY": "localhost,127.0.0.1", "NODE_USE_ENV_PROXY": "0",
            }
            log_path = tmp_path / "node-runtime.log"
            with log_path.open("wb") as log:
                process = await asyncio.create_subprocess_exec(
                    node, "dist/index.js", cwd=service, env=env, stdout=log, stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                async with httpx.AsyncClient(base_url=runtime_url, trust_env=False) as client:
                    for _ in range(200):
                        if process.returncode is not None:
                            break
                        try:
                            health = await client.get("/health", timeout=0.1)
                            if health.is_success:
                                break
                        except httpx.HTTPError:
                            pass
                        await asyncio.sleep(0.025)
                    else:
                        raise RuntimeError(f"Node runtime did not start: {log_path.read_text(encoding='utf-8')}")
                    assert process.returncode is None, log_path.read_text(encoding="utf-8")
                    yield container, model, client
        finally:
            await container.pi_runtime.close()
            if process is not None and process.returncode is None:
                process.terminate()
                await asyncio.wait_for(process.wait(), timeout=5)
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=5)


async def test_pi_work_plan_is_a_proposal_without_tools(live_runtime):
    container, model, client = live_runtime
    user = {"id": "contract-user", "role": "student"}
    result = await container.orchestrator.answer(
        QUESTION, session_id="work-chat", user_id=user["id"], dept_ids=["support"],
    )
    agent = WorkAgent(container.store, container.pi_runtime)
    order = await agent.prepare(user, result["trace_id"], "请检查电池")
    assert order.planner == "pi" and order.title == "电池检查"
    assert order.status == "draft" and order.dept_id == "support"
    role, body = model.requests[-1]
    assert role == "work_plan" and not body.get("tools")
    assert "Cell-14" in str(body["messages"][-1])
    response = await client.post("/v1/agent/run", headers={"X-Internal-Token": TOKEN}, json={
        "agentType": "work_plan", "systemPrompt": "拟定待办", "prompt": "请检查电池",
        "allowedTools": ["list_departments", "save_rule"],
    })
    assert response.raise_for_status().json()["data"]["allowedTools"] == []
    assert not model.requests[-1][1].get("tools")


async def test_python_qa_and_loop_use_all_five_real_pi_stages(live_runtime):
    container, model, _ = live_runtime
    result = await container.orchestrator.answer(
        QUESTION, session_id="contract-chat", user_id="contract-user", dept_ids=["support"],
    )
    assert result["answer"] == ANSWER
    assert result["intent_type"] == "regulation_consult"
    assert result["verification"]["status"] == "passed" and result["verification"]["score"] == 0.97
    assert result["citations"][0]["file_name"] == "camera.txt"
    assert SOURCE in result["citations"][0]["snippet"]
    await container.feedback_collector.collect_explicit(
        "contract-chat", "contract-user", QUESTION, "incorrect draft", "correction",
    )
    cycle = await container.loop_engine.run_cycle()
    assert cycle["reflect"]["root_causes"] == {"contract_model": 1}
    assert [role for role, _ in model.requests] == ["intent", "rewrite", "answer", "verify", "reflect"]
    assert all(not body.get("tools") for _, body in model.requests)
    for role in ("answer", "verify"):
        body = next(body for stage, body in model.requests if stage == role)
        content = body["messages"][-1]["content"]
        text = content if isinstance(content, str) else "".join(part["text"] for part in content)
        assert SOURCE in text


async def test_tool_round_trip_returns_only_final_assistant_output(live_runtime):
    container, model, _ = live_runtime
    result = await container.pi_runtime.run_json(
        "intent", "contract-tools", "List the configured department.", allowed_tools=["list_departments"],
    )
    assert [role for role, _ in model.requests] == ["tool_call", "tool_result"]
    initial, followup = (body for _, body in model.requests)
    assert [tool["function"]["name"] for tool in initial["tools"]] == ["list_departments"]
    assert followup["messages"][-1]["content"] == "support(技术支持)"
    assert result == {"department": "support"}


async def test_invalid_output_and_provider_stream_failure_fall_back(live_runtime):
    container, model, _ = live_runtime
    runtime = container.pi_runtime
    model.invalid_rewrite = True
    assert await container.orchestrator.query_rewriter.rewrite("offline fallback query") == ["offline fallback query"]
    assert await runtime.run_text("answer", "contract-broken-stream", "Return complete text.") is None
    assert [role for role, _ in model.requests] == ["bad_json", "broken_stream"]


async def test_deadline_cancels_the_upstream_model_stream(live_runtime):
    container, model, _ = live_runtime
    assert await container.pi_runtime.run_text("answer", "contract-ready", "Warm the local stream transport.") == "Ready."
    result = await container.pi_runtime.run_text(
        "answer", "contract-timeout", "Return complete text.", timeout_seconds=1.0,
    )
    assert result is None
    assert model.stalled.is_set(), "the deadline test must actually start streaming upstream"
    await asyncio.wait_for(model.stalled_closed.wait(), timeout=2)


async def test_bad_and_unauthorized_requests_do_not_call_model(live_runtime):
    _, model, client = live_runtime
    request = {"agentType": "intent", "systemPrompt": "blocked", "prompt": "Reject before execution."}
    assert (await client.post("/v1/agent/run", json=request)).status_code == 401
    headers = {"X-Internal-Token": TOKEN}
    for malformed in (
        {"allowedTools": "list_departments"}, {"prompt": True}, {"timeoutMs": "not-a-number"},
    ):
        response = await client.post("/v1/agent/run", json={**request, **malformed}, headers=headers)
        assert response.status_code == 400
    assert not model.requests
