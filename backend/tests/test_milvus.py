"""Milvus selection and retrieval regressions. Live tests use the optional Lite extra."""
from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from app.deps import build_container
from app.llm.embeddings import EmbeddingClient
from app.main import create_app
from app.retrieval.bm25 import SharedBM25Index
from app.retrieval.milvus_store import MilvusSchemaError, MilvusVectorStore
from app.storage.redis_store import RedisSessionStore
from scripts import backfill_milvus


def test_milvus_needs_mongo_and_a_configured_endpoint(settings):
    selected = settings.model_copy(update={"vector_backend": "milvus"})
    with pytest.raises(ValueError, match="STORAGE_MODE=mongo"):
        build_container(selected)
    with pytest.raises(ValueError, match="MILVUS_URI"):
        build_container(selected.model_copy(update={"storage_mode": "mongo"}))


async def test_failed_vector_cleanup_preserves_previous_version_and_allows_retry(fresh_container, tmp_path, monkeypatch):
    container = fresh_container
    path = tmp_path / "manual.txt"
    path.write_text("Shutter manual version one. Press the main dial.", encoding="utf-8")
    previous = await container.indexer.ingest(path, "camera")
    path.write_text("Shutter manual version two. Press the blue button.", encoding="utf-8")

    with monkeypatch.context() as patches:
        patches.setattr(container.vector_store, "add", AsyncMock(side_effect=RuntimeError("upsert failed")))
        patches.setattr(container.vector_store, "delete_by_doc", AsyncMock(side_effect=RuntimeError("delete failed")))
        with pytest.raises(RuntimeError, match="upsert failed"):
            await container.indexer.ingest(path, "camera")
    assert [document["_id"] for document in await container.store.list_documents()] == [previous["_id"]]
    assert (await container.store.get_document(previous["_id"]))["status"] == "active"

    retry = await container.indexer.ingest(path, "camera")
    assert retry["supersedes"] == previous["_id"]
    assert (await container.store.get_document(previous["_id"]))["status"] == "archived"


@pytest.fixture
def lite_uri(tmp_path):
    pytest.importorskip("pymilvus")
    pytest.importorskip("milvus_lite")
    return str(tmp_path / "milvus.db")


async def test_milvus_lite_scopes_upsert_delete_and_restart(lite_uri):
    vector = [1.0, 0.0]
    camera = {"doc_id": "camera-manual", "dept_id": "相机", "chunk_index": 0}
    billing = {"doc_id": "billing", "dept_id": "billing", "chunk_index": 0}
    store = MilvusVectorStore(lite_uri, "retrieval", 2, 10)
    peer = MilvusVectorStore(lite_uri, "retrieval", 2, 10)
    try:
        await asyncio.gather(store.connect(), peer.connect())
        await store.ping()
        assert await store.count() == 0
        assert await store.search([], doc_ids=set()) == []
        await peer.add("camera", [0.0, 1.0], camera)
        await peer.close()
        await store.add("camera", vector, {**camera, "content": "Untrusted indexed content"})
        await store.add("billing", vector, billing)
        assert await store.count() == 2
        hit = {"id": "camera", "score": 1.0, **camera}
        assert await store.search(vector, dept_id="相机") == [hit]
        assert await store.search(vector, dept_id="相机", doc_ids={"billing"}) == []
        assert await store.search(vector, dept_id='" or id != "" or dept_id == "') == []
        allowed = {f"absent-{i:04}" for i in range(256)} | {"camera-manual"}
        assert await store.search(vector, top_k=1, doc_ids=allowed) == [hit]
    finally:
        await peer.close()
        await store.close()

    mismatch = MilvusVectorStore(lite_uri, "retrieval", 3, 10)
    try:
        with pytest.raises(MilvusSchemaError, match="dimension"):
            await mismatch.connect()
    finally:
        await mismatch.close()

    restarted = MilvusVectorStore(lite_uri, "retrieval", 2, 10)
    try:
        assert await restarted.search(vector, dept_id="相机") == [hit]
        await restarted.delete_by_doc("camera-manual")
        await restarted.delete_by_doc("camera-manual")
        assert await restarted.count() == 1
        assert await restarted.search(vector, dept_id="相机") == []
    finally:
        await restarted.close()


async def test_milvus_mongo_active_evidence_after_restart(settings, tmp_path, lite_uri, monkeypatch):
    mongo_uri = os.getenv("FACT_PLANE_MONGODB_URI")
    if not mongo_uri:
        pytest.skip("requires FACT_PLANE_MONGODB_URI for a disposable MongoDB")
    configured = settings.model_copy(update={
        "storage_mode": "mongo", "vector_backend": "milvus", "milvus_uri": lite_uri,
        "mongodb_uri": mongo_uri, "mongodb_db": f"milvus_test_{uuid4().hex}",
        "internal_api_token": "milvus-test-token", "dept_id": "camera", "seed_demo_users": False,
    })
    writer = build_container(configured)
    legacy = build_container(configured.model_copy(update={"vector_backend": "mongo"}))
    await writer.mongo.connect()
    try:
        path = tmp_path / "manual.txt"
        path.write_text("Shutter manual version one. Use the red button.", encoding="utf-8")
        await legacy.mongo.connect()
        previous = await legacy.indexer.ingest(path, "camera")
        foreign = await legacy.indexer.ingest(path, "billing")
        await legacy.mongo.close()
        monkeypatch.setattr(backfill_milvus, "get_settings", lambda: configured)
        await backfill_milvus.main()
        await backfill_milvus.main()
        assert await writer.vector_store.count() == 2
        assert isinstance(writer.bm25, SharedBM25Index)

        path.write_text("Shutter manual version two. Use the blue button.", encoding="utf-8")
        current = await writer.indexer.ingest(path, "camera")
        query = "shutter"
        vector = await writer.embeddings.embed_query(query)
        old_chunk, = await writer.store.list_chunks_by_doc(previous["_id"])
        foreign_chunk, = await writer.store.list_chunks_by_doc(foreign["_id"])
        assert await writer.vector_store.count() == 2
        # Simulate stale candidates and a candidate with a misleading department tag.
        await writer.vector_store.add(old_chunk["_id"], vector, {
            "doc_id": previous["_id"], "dept_id": "camera", "chunk_index": 0,
        })
        await writer.vector_store.add(foreign_chunk["_id"], vector, {
            "doc_id": foreign["_id"], "dept_id": "camera", "chunk_index": 0,
        })
        await writer.vector_store.add("missing", vector, {
            "doc_id": current["_id"], "dept_id": "camera", "chunk_index": 0,
        })
        await writer.vector_store.close()

        app = create_app(configured)
        with monkeypatch.context() as startup_patches:
            startup_embed = AsyncMock(side_effect=AssertionError("startup embedding"))
            startup_patches.setattr(EmbeddingClient, "embed", startup_embed)
            # Mongo and Milvus are real, and Redis is not needed for retrieval.
            startup_patches.setattr(RedisSessionStore, "connect", AsyncMock())
            async with app.router.lifespan_context(app):
                startup_embed.assert_not_awaited()
                startup_patches.undo()
                reader = app.state.container
                assert await reader.vector_store.count() == 4
                monkeypatch.setattr(reader.session_store, "ping", AsyncMock())
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    async def retrieve(*departments):
                        return await client.post(
                            "/api/v1/internal/retrieve", json={"query": query, "dept_ids": departments},
                            headers={"X-Internal-Token": configured.internal_api_token},
                        )

                    assert (await client.get("/readyz")).json() == {"status": "ready"}
                    response = await retrieve("camera")
                    response.raise_for_status()
                    hit, = response.json()["data"]
                    assert hit["doc_id"] == current["_id"]
                    assert "Use the blue button" in hit["content"]
                    assert hit["fusion_score"] > 0.5
                    assert (await retrieve("billing")).status_code == 403
                assert await reader.retrieval_agent.retrieve([query], ["camera"], doc_ids={previous["_id"]}) == []
    finally:
        await writer.vector_store.close()
        await legacy.mongo.close()
        await writer.mongo.client.drop_database(configured.mongodb_db)
        await writer.mongo.close()
