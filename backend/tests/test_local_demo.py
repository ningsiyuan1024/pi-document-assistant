import asyncio
import json
import shutil
from pathlib import Path

import httpx
import pytest

from scripts.local_demo import DEFAULT_DOCUMENTS, create_local_app


@pytest.mark.asyncio
async def test_default_demo_answers_a_followup_offline(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unused")
    monkeypatch.setenv("PI_AGENT_ENABLED", "true")

    async def unexpected_network_request(self, request):
        pytest.fail(f"演示尝试访问外部服务 {request.url.host}")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", unexpected_network_request)
    app = create_local_app(DEFAULT_DOCUMENTS)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://local") as client:
            login = await client.post("/api/v1/auth/login", json={"username": "student", "password": "student123"})
            login.raise_for_status()
            client.headers["Authorization"] = "Bearer " + login.json()["data"]["token"]
            reply = await client.post("/api/v1/chat", json={"query": "随机附带的电池是什么型号？"})
            reply.raise_for_status()
            first = reply.json()["data"]
            assert first["answer"] == "请问设备型号是什么？"
            assert first["citations"] == []
            followup = await client.post("/api/v1/chat", json={"query": "Demo-A10", "session_id": first["session_id"]})
            followup.raise_for_status()
            result = followup.json()["data"]
            assert "Cell-28" in result["answer"] and "Cell-14" not in result["answer"]
            documents = result["route"]["applicability"]["documents"]
            assert {doc["file_name"] for doc in documents} == {"Demo-A10.html"}
            assert {c["file_name"] for c in result["citations"]} == {"Demo-A10.html"}
            assert {c["doc_id"] for c in result["citations"]} == {doc["doc_id"] for doc in documents}


@pytest.mark.asyncio
async def test_demo_accepts_custom_directory_without_a_manifest(tmp_path):
    (tmp_path / "读者指南.txt").write_text("补办借阅证，请到一层服务台。", encoding="utf-8")
    app = create_local_app(tmp_path)
    async with app.router.lifespan_context(app):
        docs = await app.state.container.store.list_documents(status="active")
        assert [doc["source"]["file_name"] for doc in docs] == ["读者指南.txt"]


@pytest.mark.asyncio
async def test_local_reader_ships_its_assets_and_uses_authenticated_chat(tmp_path):
    from app.main import create_app

    (tmp_path / "读者指南.txt").write_text("补办借阅证，请到一层服务台。", encoding="utf-8")
    local = create_local_app(tmp_path)
    async with local.router.lifespan_context(local), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=local), base_url="http://local",
    ) as client:
        html = await client.get("/", headers={"Accept": "text/html"})
        assert html.headers["content-type"].startswith("text/html")
        assert "向文档提问" in html.text and str(tmp_path) not in html.text
        for path in ("/reader-assets/reader.js", "/reader-assets/reader.css"):
            assert (await client.get(path)).is_success
        assert (await client.get("/")).json()["health"] == "/healthz"
        assert (await client.post("/api/v1/chat", json={"query": "借阅证"})).status_code == 401

    service = create_app(local.state.settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=service), base_url="http://service") as client:
        assert (await client.get("/", headers={"Accept": "text/html"})).json()["health"] == "/healthz"
        assert (await client.get("/reader-assets/reader.js")).status_code == 404


@pytest.mark.asyncio
async def test_custom_manifest_routes_files_to_their_departments(tmp_path):
    for path in DEFAULT_DOCUMENTS.glob("*.html"):
        shutil.copy(path, tmp_path)
    manifest = json.loads((DEFAULT_DOCUMENTS / "applicability.json").read_text(encoding="utf-8"))
    for binding in manifest["bindings"]:
        binding["department"] = "printer"
    a10 = manifest["bindings"][1]
    manifest["bindings"].extend([{**a10, "department": "repair"}, {**a10, "version": "2.0"}])
    (tmp_path / "applicability.json").write_text(json.dumps(manifest), encoding="utf-8")

    app = create_local_app(tmp_path)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://local") as client:
            login = await client.post("/api/v1/auth/login", json={"username": "student", "password": "student123"})
            login.raise_for_status()
            client.headers["Authorization"] = "Bearer " + login.json()["data"]["token"]
            for department in ("printer", "repair"):
                reply = await client.post("/api/v1/chat", json={
                    "query": "Demo-A10 随机附带的电池是什么型号？", "dept_ids": [department],
                })
                reply.raise_for_status()
                result = reply.json()["data"]
                assert "Cell-28" in result["answer"]
                assert {c["dept_id"] for c in result["citations"]} == {department}


@pytest.mark.asyncio
async def test_local_demo_upload_becomes_queryable(tmp_path):
    (tmp_path / "启动说明.txt").write_text("测试工作区。", encoding="utf8")
    app = create_local_app(tmp_path)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            auth = await api.post("/api/v1/auth/login", json={"username": "admin", "password": "admin123"})
            headers = {"Authorization": "Bearer " + auth.json()["data"]["token"]}
            uploaded = await api.post("/api/v1/documents/upload", headers=headers, data={"dept_id": "support"},
                                      files={"file": ("新手册.txt", "显示器支架编号为 STAND-57。".encode(), "text/plain")})
            job_id = uploaded.json()["data"]["job_id"]
            for _ in range(50):
                job = (await api.get(f"/api/v1/documents/jobs/{job_id}", headers=headers)).json()["data"]
                if job["status"] in {"completed", "failed"}:
                    break
                await asyncio.sleep(0.05)
            assert job["status"] == "completed", job.get("result")
            answer = (await api.post("/api/v1/chat", headers=headers, json={"query": "显示器支架编号是什么？"})).json()["data"]
            assert "STAND-57" in answer["answer"]
            assert job["result"]["document_id"] in {c["doc_id"] for c in answer["citations"]}

@pytest.mark.asyncio
async def test_upload_over_limit_releases_temporary_file(tmp_path):
    (tmp_path / "说明.txt").write_text("测试资料", encoding="utf8")
    app = create_local_app(tmp_path)
    async with app.router.lifespan_context(app):
        app.state.settings.max_upload_mb = 0
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            login = await api.post("/api/v1/auth/login", json={"username": "admin", "password": "admin123"})
            response = await api.post(
                "/api/v1/documents/upload", headers={"Authorization": "Bearer " + login.json()["data"]["token"]},
                data={"dept_id": "support"}, files={"file": ("note.txt", b"test", "text/plain")},
            )
        assert response.status_code == 413
        assert list(Path(app.state.settings.upload_storage_dir).iterdir()) == []
