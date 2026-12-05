"""Exercise source-of-truth retrieval through the app's configured adapters."""

from __future__ import annotations

import os
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.api.router import api_router
from app.deps import build_container


@pytest.fixture
async def fact_plane_container(settings):
    settings = settings.model_copy(update={"vector_backend": "mongo", "internal_api_token": "fact-plane-test"})
    mongo_uri = os.getenv("FACT_PLANE_MONGODB_URI")
    if mongo_uri:
        settings = settings.model_copy(update={
            "storage_mode": "mongo",
            "mongodb_uri": mongo_uri,
            "mongodb_db": f"fact_plane_test_{uuid4().hex}",
        })
    container = build_container(settings)
    if container.mongo is not None:
        await container.mongo.connect()
        await container.mongo.ping()
    try:
        yield container
    finally:
        if container.mongo is not None:
            try:
                await container.mongo.client.drop_database(settings.mongodb_db)
            finally:
                await container.mongo.close()


async def test_retrieval_route_uses_active_store_evidence(fact_plane_container, tmp_path):
    container = fact_plane_container
    store = container.store
    vectors = container.vector_store
    query = "shutter"
    vector = await container.embeddings.embed_query(query)

    path = tmp_path / "camera.txt"
    path.write_text("Old shutter procedure. Use the red key.", encoding="utf-8")
    old = await container.indexer.ingest(path, "camera")
    old_chunks = await store.list_chunks_by_doc(old["_id"])
    path.write_text("Current shutter procedure. Use the blue key.", encoding="utf-8")
    active = await container.indexer.ingest(path, "camera")
    assert active["supersedes"] == old["_id"]
    assert (await store.get_document(old["_id"]))["status"] == "archived"
    for chunk in old_chunks:
        await vectors.add(chunk["_id"], vector, {"doc_id": old["_id"], "dept_id": "camera"})

    for doc_id, department, fields in [
        ("vector-only", "camera", {"content": "Turn the main dial."}),
        ("empty", "camera", {}),
        ("foreign", "billing", {"content": "Billing department procedure."}),
        ("missing-chunk", "camera", None),
    ]:
        await store.insert_document({"_id": doc_id, "dept_id": department, "title": doc_id, "status": "active"})
        chunk_id = f"{doc_id}:0"
        if fields is not None:
            await store.insert_chunks([{"_id": chunk_id, "doc_id": doc_id, "dept_id": department, **fields}])
        await vectors.add(chunk_id, vector, {
            "doc_id": active["_id"], "dept_id": "camera", "content": "Stale shutter instructions.",
            "doc_title": "Stale title", "section_path": ["Stale heading"], "metadata": {"page": 900},
        })

    app = FastAPI()
    app.state.container = container
    app.include_router(api_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/internal/retrieve", json={"query": query, "dept_ids": ["camera"], "top_k": 5},
            headers={"X-Internal-Token": container.settings.internal_api_token},
        )
    response.raise_for_status()
    hits = response.json()["data"]
    assert [hit["doc_id"] for hit in hits] == [active["_id"], "vector-only"]
    current, vector_only = hits
    assert "Use the blue key" in current["content"]
    assert current["fusion_score"] > 0.5 >= vector_only["fusion_score"]
    assert "rerank_score" in current and "rerank_score" in vector_only
    assert vector_only["doc_id"] == "vector-only"
    assert vector_only["doc_title"] == "vector-only"
    assert vector_only["content"] == "Turn the main dial."
    assert "section_path" not in vector_only and "metadata" not in vector_only

    scoped = await container.retrieval_agent.retrieve([query], ["camera"], doc_ids={active["_id"], old["_id"]})
    assert [chunk["doc_id"] for chunk in scoped] == [active["_id"]]


async def test_global_retrieval_rejects_chunk_in_wrong_department(fact_plane_container):
    container = fact_plane_container
    await container.store.insert_document({
        "_id": "billing-manual", "dept_id": "billing", "title": "Billing", "status": "active",
    })
    await container.store.insert_chunks([
        {"_id": "billing-manual:0", "doc_id": "billing-manual", "dept_id": "billing",
         "chunk_index": 0, "content": "Shutter is an invoicing term."},
        {"_id": "billing-manual:1", "doc_id": "billing-manual", "dept_id": "camera",
         "chunk_index": 1, "content": "Shutter camera text filed under the wrong department."},
    ])
    vector = await container.embeddings.embed_query("shutter")
    await container.vector_store.add("billing-manual:1", vector, {"doc_id": "billing-manual", "dept_id": "camera"})
    hits = await container.retrieval_agent.retrieve(["shutter"])
    assert [hit["id"] for hit in hits] == ["billing-manual:0"]
