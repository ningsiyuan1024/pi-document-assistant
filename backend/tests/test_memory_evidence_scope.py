"""Check the memory presented to the next model call and its actual source records."""
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.api.router import api_router
from app.harness.base import Intent


async def seed(c, document, department):
    await c.store.insert_document({"_id": document, "dept_id": department, "status": "active", "version": "1"})
    await c.store.insert_chunks([{"_id": document + ":0", "doc_id": document, "dept_id": department,
                                  "chunk_index": 0, "content": "表单交到一楼服务台。"}])
    return {"doc_id": document, "chunk_id": document + ":0", "document_version": "1"}


@pytest.mark.asyncio
async def test_organization_reference_binds_clause_to_its_actual_parent(fresh_container):
    c = fresh_container
    a = await seed(c, "form-a", "east")
    b = await seed(c, "form-b", "west")
    with pytest.raises(ValueError):
        await c.organization_memory.publish("department", "faq", "表单", "交表说明",
                                            [a, {**a, "chunk_id": b["chunk_id"]}], "east")


@pytest.mark.asyncio
async def test_global_memory_obeys_request_scope_without_invalidating_other_readers(fresh_container):
    c = fresh_container
    ref = await seed(c, "form-a", "east")
    item = await c.organization_memory.publish("global", "faq", "交表", "交表说明", [ref])
    outside = await c.memory_context_builder.build("s1", "reader", "交表", ["west"])
    assert outside.org_items == [] and outside.evidence_chunks == []
    inside = await c.memory_context_builder.build("s2", "reader", "交表", ["east"])
    assert inside.memory_ids == [item["_id"]]
    assert [chunk["doc_id"] for chunk in inside.evidence_chunks] == ["form-a"]


@pytest.mark.asyncio
async def test_prompt_budget_also_limits_summary_entities_and_org_evidence(fresh_container):
    c = fresh_container
    ref = await seed(c, "form-a", "east")
    item = await c.organization_memory.publish("department", "faq", "交表", "交表说明", [ref], "east")
    await c.working_memory.set_summary("s1", "以往的对话摘要" * 100)
    await c.working_memory.set_intent("s1", {"entities": {"项目": "历史项目" * 50}})
    c.memory_context_builder.max_chars = 20
    context = await c.memory_context_builder.build("s1", "reader", "交表", ["east"])
    assert len(context.prompt_text()) <= 20
    assert context.memory_ids == [] and context.evidence_chunks == []
    assert (await c.store.get("org_memory_items", item["_id"]))["usage_count"] == 0


@pytest.mark.parametrize("path", ["/api/v1/chat", "/api/v1/chat/stream", "/api/v1/internal/dept/answer"])
async def test_org_memory_uses_authenticated_account_role(fresh_container, monkeypatch, path):
    c = fresh_container
    internal = path.startswith("/api/v1/internal/")
    if internal:
        c.settings.dept_id = "east"
        c.settings.internal_api_token = "memory-scope-test"
    await c.store.upsert_department({"_id": "east", "name": "East"})
    for role in ("student", "admin"):
        await c.store.upsert_user({"_id": role, "role": role, "dept_id": "east"})
    ref = await seed(c, "form-a", "east")
    item = await c.organization_memory.publish(
        "department", "faq", "archive", "archive restricted memory marker", [ref], "east", access_scope=["admin"],
    )
    infer = AsyncMock(side_effect=[
        Intent(user_role="admin", depts=["east"]),
        Intent(user_role="student", depts=["east"]),
    ])
    rewrite = AsyncMock(return_value=["archive"])
    monkeypatch.setattr(c.orchestrator.intent_agent, "infer", infer)
    monkeypatch.setattr(c.orchestrator.query_rewriter, "rewrite", rewrite)
    app = FastAPI()
    app.state.container = c
    app.include_router(api_router)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for role in ("student", "admin"):
            if internal:
                response = await client.post(path, headers={"X-Internal-Token": c.settings.internal_api_token},
                                             json={"query": "archive", "dept_id": "east", "user_id": role})
            else:
                response = await client.post(path, headers={"Authorization": f"Bearer {c.auth.issue_token(role)}"},
                                             json={"query": "archive"})
            response.raise_for_status()
            memory_prompt = rewrite.await_args.args[2]
            assert ("archive restricted memory marker" in memory_prompt) == (role == "admin")
    assert (await c.store.get("org_memory_items", item["_id"]))["usage_count"] == 1


async def test_department_transport_sends_session_context_without_org_memory(fresh_container, monkeypatch):
    c = fresh_container
    c.settings.dept_agents_enabled = True
    await c.store.upsert_department({"_id": "east", "name": "East"})
    await c.store.upsert_department({"_id": "west", "name": "West"})
    await c.store.upsert_user({"_id": "admin", "role": "admin"})
    ref = await seed(c, "form-a", "east")
    await c.organization_memory.publish(
        "department", "faq", "archive", "archive restricted memory marker", [ref], "east", access_scope=["admin"],
    )
    monkeypatch.setattr(c.orchestrator.intent_agent, "infer", AsyncMock(
        return_value=Intent(user_role="admin", depts=["east", "west"]),
    ))
    answer_many = AsyncMock(return_value=([], []))
    monkeypatch.setattr(c.dept_agent_client, "answer_many", answer_many)
    app = FastAPI()
    app.state.container = c
    app.include_router(api_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/v1/chat", headers={"Authorization": f"Bearer {c.auth.issue_token('admin')}"},
                                     json={"query": "archive", "dept_ids": ["east", "west"]})
        response.raise_for_status()
    assert "archive restricted memory marker" not in answer_many.await_args.args[4]
    assert "archive" in answer_many.await_args.args[4]


async def test_multibyte_budget_applies_after_department_forwarding(fresh_container):
    from app.memory.context_builder import MemoryContext
    builder = fresh_container.memory_context_builder
    builder.max_tokens = 36
    context = MemoryContext(session={"summary": "原文" * 50})
    builder._apply_budget(context)
    rendered = builder.render(context, "🙂会话" * 1000)
    assert rendered.endswith(context.prompt_text()) and len(rendered.encode()) <= 36
    assert builder.budget_record(rendered)["unit"] == "utf8_bytes"


async def test_model_tokenizer_budget_ignores_truncation_in_supplied_file(settings, tmp_path):
    from app.deps import build_container
    from app.memory.context_builder import MemoryContext
    tokenizers = pytest.importorskip("tokenizers")
    tokenizer = tokenizers.Tokenizer(tokenizers.models.WordLevel({"[UNK]": 0, "word": 1}, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = tokenizers.pre_tokenizers.Whitespace()
    tokenizer.enable_truncation(1)
    path = tmp_path / "tokenizer.json"
    tokenizer.save(str(path))
    builder = build_container(settings.model_copy(update={
        "memory_context_max_tokens": 8, "memory_tokenizer_path": str(path)})).memory_context_builder
    context = MemoryContext(session={"summary": "word " * 60})
    builder._apply_budget(context)
    rendered = builder.render(context, "old " * 100)
    record = builder.budget_record(rendered)
    assert record["unit"] == "tokenizer_tokens" and 1 < record["used"] <= 8
    assert len(rendered.encode()) > record["used"]
