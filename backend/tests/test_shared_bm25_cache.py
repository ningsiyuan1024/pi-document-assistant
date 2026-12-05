"""Shared lexical ranks reuse only a current, bounded active snapshot."""
from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.deps import build_container
from app.retrieval.shared_bm25 import CachedSharedBM25Index
from app.storage.store import MemoryStore


async def add_document(store, doc_id, department, *, legacy=False):
    doc = {"_id": doc_id, "dept_id": department, "status": "active"}
    if not legacy:
        doc.update(
            version="1.0", updated_at="2026-12-04T00:00:00Z", chunk_count=1,
            source={"file_name": f"{doc_id}.txt", "file_hash": f"hash-{doc_id}"},
        )
    await store.insert_document(doc)
    await store.insert_chunks([{
        "_id": f"{doc_id}:0", "doc_id": doc_id, "dept_id": department, "content": "alpha",
    }])


async def test_concurrent_warm_scoped_queries_read_payload_once(monkeypatch):
    store = MemoryStore()
    await add_document(store, "west", "other")
    await add_document(store, "wrong-doc", "support")
    await add_document(store, "target", "support")
    read = AsyncMock(wraps=store.list_active_chunks)
    snapshots = AsyncMock(wraps=store.list_active_index_documents)
    monkeypatch.setattr(store, "list_active_chunks", read)
    monkeypatch.setattr(store, "list_active_index_documents", snapshots)
    index = CachedSharedBM25Index(store)

    results = await asyncio.gather(*(
        index.search("alpha", top_k=1, dept_id="support", doc_ids={"west", "target"}) for _ in range(6)
    ))
    assert all([hit["id"] for hit in hits] == ["target:0"] and "content" not in hits[0] for hits in results)
    read.assert_awaited_once()
    snapshot_count = snapshots.await_count
    assert await index.search("alpha", dept_id="support", doc_ids=set()) == []
    assert snapshots.await_count == snapshot_count


async def test_legacy_document_rebuilds_and_cache_capacity_evicts(monkeypatch):
    store = MemoryStore()
    for doc_id in ("a", "b", "c"):
        await add_document(store, doc_id, doc_id)
    await add_document(store, "legacy", "legacy", legacy=True)
    read = AsyncMock(wraps=store.list_active_chunks)
    monkeypatch.setattr(store, "list_active_chunks", read)
    index = CachedSharedBM25Index(store, max_scopes=2)
    assert await index.search("alpha", dept_id="legacy")
    chunk = (await store.list_chunks_by_doc("legacy"))[0]
    await store.upsert("chunks", {**chunk, "content": "delta"})
    assert await index.search("alpha", dept_id="legacy") == []
    for doc_id in ("a", "b", "c", "a"):
        assert await index.search("alpha", dept_id=doc_id)
    assert read.await_count == 6


async def test_oversize_scope_rebuilds_without_truncating_ranks(monkeypatch):
    store = MemoryStore()
    await add_document(store, "first", "support")
    await add_document(store, "second", "support")
    read = AsyncMock(wraps=store.list_active_chunks)
    monkeypatch.setattr(store, "list_active_chunks", read)
    index = CachedSharedBM25Index(store, max_documents=1)
    for _ in range(2):
        hits = await index.search("alpha", dept_id="support")
        assert {hit["id"] for hit in hits} == {"first:0", "second:0"}
    assert read.await_count == 2


async def test_active_snapshot_changes_with_document_identity_and_scope(monkeypatch):
    store = MemoryStore()
    await add_document(store, "original", "support")
    read = AsyncMock(wraps=store.list_active_chunks)
    monkeypatch.setattr(store, "list_active_chunks", read)
    index = CachedSharedBM25Index(store)
    assert await index.search("original", dept_id="support")
    await store.update_document("original", {"source": {"file_name": "renamed.txt", "file_hash": "same-file-hash"}})
    assert await index.search("original", dept_id="support") == []
    assert await index.search("renamed", dept_id="support")
    assert read.await_count == 2

    await store.update_document("original", {"version": "1.1"})
    assert await index.search("renamed", dept_id="support")
    assert read.await_count == 3
    await store.update_document("original", {"dept_id": "moved"})
    assert await index.search("renamed", dept_id="support") == []
    assert await index.search("renamed", dept_id="moved") == []
    chunk = (await store.list_chunks_by_doc("original"))[0]
    await store.upsert("chunks", {**chunk, "dept_id": "moved"})
    assert await index.search("renamed", dept_id="moved")
    assert read.await_count == 5


async def test_independent_mongo_writer_switches_warm_bm25(settings, tmp_path, monkeypatch):
    mongo_uri = os.getenv("FACT_PLANE_MONGODB_URI")
    if not mongo_uri:
        pytest.skip("requires FACT_PLANE_MONGODB_URI for a disposable MongoDB")
    configured = settings.model_copy(update={
        "storage_mode": "mongo", "vector_backend": "mongo", "mongodb_uri": mongo_uri,
        "mongodb_db": f"bm25_cache_test_{uuid4().hex}",
    })
    writer = build_container(configured)
    reader = build_container(configured)
    await writer.mongo.connect()
    await reader.mongo.connect()
    try:
        path = tmp_path / "policy.txt"
        path.write_text("Policy alpha requires a green form.", encoding="utf-8")
        original = await writer.indexer.ingest(path, "support")
        read = AsyncMock(wraps=reader.store.list_active_chunks)
        monkeypatch.setattr(reader.store, "list_active_chunks", read)
        assert isinstance(reader.bm25, CachedSharedBM25Index)
        for _ in range(3):
            hits = await reader.retrieval_agent.retrieve(["alpha"], ["support"])
            assert {hit["doc_id"] for hit in hits} == {original["_id"]}
            assert "green form" in hits[0]["content"]
        read.assert_awaited_once()

        path.write_text("Policy alpha requires an orange form.", encoding="utf-8")
        replacement = await writer.indexer.ingest(path, "support")
        hits = await reader.retrieval_agent.retrieve(["alpha"], ["support"])
        assert {hit["doc_id"] for hit in hits} == {replacement["_id"]}
        assert "orange form" in hits[0]["content"]
        assert read.await_count == 2
        assert await reader.retrieval_agent.retrieve(["alpha"], ["support"], doc_ids={original["_id"]}) == []

        await writer.indexer.set_status(replacement["_id"], "archived")
        assert await reader.retrieval_agent.retrieve(["alpha"], ["support"]) == []
        assert read.await_count == 2
    finally:
        await reader.mongo.close()
        await writer.mongo.client.drop_database(configured.mongodb_db)
        await writer.mongo.close()
