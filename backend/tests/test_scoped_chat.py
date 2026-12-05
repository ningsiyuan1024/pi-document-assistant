import json

import httpx
import pytest
from fastapi import FastAPI

from app.api.router import api_router
from app.deps import build_container


@pytest.fixture
async def scoped_chat(settings, tmp_path):
    manuals = [
        ("software", "工作台-2.1.txt", "工作台 v2.1 导出报表时点击「旧版下载」。"),
        ("software", "工作台-2.10.txt", "工作台 v2.10 导出报表时点击「生成归档」。"),
        ("school", "本科生指南.txt", "本科生补办借阅证请到明德楼一层服务台。"),
        ("school", "研究生指南.txt", "研究生补办借阅证也请到明德楼一层服务台。"),
        ("public_library", "读者指南.txt", "补办借阅证请到市图书馆西门。"),
    ]
    manifest = {"bindings": [
        {"model": "工作台", "version": version, "department": "software", "file_name": filename,
         "source": "合成测试手册的版本标记"}
        for version, filename in [("2.1", "工作台-2.1.txt"), ("2.10", "工作台-2.10.txt")]
    ], "clarifications": [{
        "terms": ["导出报表"], "models": ["工作台"], "versions": ["2.1", "2.10"],
        "question": "你使用的工作台是什么版本？",
    }]}
    path = tmp_path / "applicability.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    container = build_container(settings.model_copy(update={"document_applicability_path": str(path)}))
    await container.store.upsert_department({"_id": "school", "name": "学校", "routing_keywords": ["报表"]})
    await container.store.upsert_department({"_id": "software", "name": "软件文档"})
    for department, filename, contents in manuals:
        manual = tmp_path / filename
        manual.write_text(contents, encoding="utf-8")
        await container.indexer.ingest(manual, department)
    await container.auth.seed_users()
    app = FastAPI()
    app.state.container = container
    app.include_router(api_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        login = await client.post("/api/v1/auth/login", json={"username": "student", "password": "student123"})
        login.raise_for_status()
        client.headers["Authorization"] = "Bearer " + login.json()["data"]["token"]
        yield client


@pytest.mark.parametrize("version, expected, excluded", [
    ("2.1", "旧版下载", "生成归档"), ("2.10", "生成归档", "旧版下载"),
])
async def test_chat_uses_matching_software_version(scoped_chat, version, expected, excluded):
    response = await scoped_chat.post("/api/v1/chat", json={
        "query": f"工作台 v{version} 怎么导出报表？", "dept_ids": ["software"],
    })
    response.raise_for_status()
    answer = response.json()["data"]
    assert expected in answer["answer"] and excluded not in answer["answer"]
    assert {c["doc_title"] for c in answer["citations"]} == {f"工作台-{version}"}


async def test_school_shared_location_without_clarification(scoped_chat):
    response = await scoped_chat.post("/api/v1/chat", json={"query": "补办借阅证去哪里？", "dept_ids": ["school"]})
    response.raise_for_status()
    answer = response.json()["data"]
    assert "明德楼一层服务台" in answer["answer"]
    assert {c["dept_id"] for c in answer["citations"]} == {"school"}


async def test_chat_requests_missing_software_version_then_resumes(scoped_chat):
    session = "software-version"
    response = await scoped_chat.post("/api/v1/chat", json={
        "query": "工作台怎么导出报表？", "dept_ids": ["software"], "session_id": session,
    })
    response.raise_for_status()
    first = response.json()["data"]
    assert first["answer"] == "你使用的工作台是什么版本？" and first["citations"] == []

    response = await scoped_chat.post("/api/v1/chat", json={"query": "版本是 2.10", "session_id": session})
    response.raise_for_status()
    second = response.json()["data"]
    assert "生成归档" in second["answer"] and "旧版下载" not in second["answer"]
    assert {c["doc_title"] for c in second["citations"]} == {"工作台-2.10"}


async def test_stream_respects_requested_department(scoped_chat):
    query = "补办借阅证去哪里？"
    for dept, location, other in [
        ("school", "明德楼一层服务台", "市图书馆西门"),
        ("public_library", "市图书馆西门", "明德楼一层服务台"),
    ]:
        response = await scoped_chat.post("/api/v1/chat/stream", json={
            "query": query, "dept_ids": [dept], "session_id": f"sse-{dept}",
        })
        response.raise_for_status()
        assert response.headers["content-type"].startswith("text/event-stream")
        frames = [line.removeprefix("data: ") for line in response.text.splitlines() if line.startswith("data: ")]
        assert frames[-1] == "[DONE]"
        answer = "".join(json.loads(frame)["delta"] for frame in frames[:-1])
        assert location in answer and other not in answer
        history = await scoped_chat.get(f"/api/v1/chat/sse-{dept}/history")
        history.raise_for_status()
        message = history.json()["data"][-1]
        assert message["content"] == answer
        assert {c["dept_id"] for c in message["citations"]} == {dept}

async def test_stream_returns_session_and_citation_metadata(scoped_chat):
    prompt = await scoped_chat.post("/api/v1/chat/stream", json={
        "query": "工作台怎么导出报表？", "dept_ids": ["software"],
    })
    prompt.raise_for_status()
    def result(response):
        frame, = [event for event in response.text.split("\n\n") if event.startswith("event: result\n")]
        return json.loads(frame.partition("data: ")[2])
    initial = result(prompt)
    assert initial["session_id"] and initial["verification"]["status"] == "clarification"
    followup = await scoped_chat.post("/api/v1/chat/stream", json={
        "session_id": initial["session_id"], "query": "2.10",
    })
    followup.raise_for_status()
    final = result(followup)
    assert final["verification"]["status"] == "extractive"
    assert {c["doc_title"] for c in final["citations"]} == {"工作台-2.10"}
    assert "生成归档" in "".join(
        json.loads(line[6:])["delta"] for line in followup.text.splitlines()
        if line.startswith("data: {")
    )

async def test_explicit_product_precedes_keyword_route_without_widening_access(scoped_chat):
    question = "工作台 v2.10 怎么导出报表？"
    automatic = (await scoped_chat.post("/api/v1/chat", json={"query": question})).json()["data"]
    assert "生成归档" in automatic["answer"]
    assert {c["dept_id"] for c in automatic["citations"]} == {"software"}
    scoped = (await scoped_chat.post("/api/v1/chat", json={"query": question, "dept_ids": ["school"]})).json()["data"]
    assert scoped["citations"] == []
    assert scoped["verification"]["has_evidence"] is False


async def test_contextual_followup_keeps_current_version_only(scoped_chat):
    async def ask(text, **extra):
        response = await scoped_chat.post("/api/v1/chat", json={"query": text, "session_id": "focused", **extra})
        response.raise_for_status()
        return response.json()["data"]

    await ask("工作台 v2.10 怎么导出报表？", dept_ids=["software"])
    followup = await ask("那我想接着下载报表，怎么做？")
    assert "生成归档" in followup["answer"] and "旧版下载" not in followup["answer"]
    assert {c["doc_title"] for c in followup["citations"]} == {"工作台-2.10"}

    switched = await ask("那工作台 v2.1 怎么导出报表？")
    assert {c["doc_title"] for c in switched["citations"]} == {"工作台-2.1"}
    new_topic = await ask("补办借阅证去哪里？", dept_ids=["school"])
    assert {c["dept_id"] for c in new_topic["citations"]} == {"school"}
    assert "明德楼" in new_topic["answer"]
