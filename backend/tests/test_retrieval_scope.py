from __future__ import annotations

from unittest.mock import Mock

import pytest

from app.harness.agents.retrieval_agent import RetrievalAgent
from app.retrieval.bm25 import BM25Index, SharedBM25Index
from app.retrieval.hybrid import HybridRetriever
from app.retrieval.reranker import HeuristicReranker
from app.retrieval.vector_store import ChromaVectorStore, MemoryVectorStore, MongoVectorStore
from app.storage.store import MemoryStore


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["bm25", "shared_bm25", "memory_vector", "mongo_vector"])
async def test_document_scope_before_top_k(embeddings, backend):
    store = MemoryStore()
    bm25 = SharedBM25Index(store) if backend == "shared_bm25" else BM25Index()
    vectors = MongoVectorStore(store) if backend == "mongo_vector" else MemoryVectorStore()
    hybrid = HybridRetriever(bm25, vectors, HeuristicReranker(), bm25_top=1, vector_top=1, top_k=1)
    agent = RetrievalAgent(hybrid, embeddings, store)

    query = "shutter"
    query_vector = await embeddings.embed_query(query)
    for doc_id, dept, content, vector in [
        ("excluded", "camera", "shutter shutter shutter", query_vector),
        ("other-dept", "printer", "shutter shutter shutter", query_vector),
        ("target", "camera", "shutter speed setting", [-x for x in query_vector]),
    ]:
        await store.insert_document({"_id": doc_id, "dept_id": dept, "status": "active"})
        chunk = {"_id": f"{doc_id}:0", "doc_id": doc_id, "dept_id": dept, "content": content}
        await store.insert_chunks([chunk])
        if backend == "bm25":
            bm25.add(chunk)
        if backend in {"memory_vector", "mongo_vector"}:
            await vectors.add(chunk["_id"], vector, {"doc_id": doc_id, "dept_id": dept})

    unrestricted = await agent.retrieve([query], ["camera"])
    assert [hit["doc_id"] for hit in unrestricted] == ["excluded"]
    scoped = await agent.retrieve([query], ["camera"], doc_ids={"target", "other-dept"})
    assert [hit["doc_id"] for hit in scoped] == ["target"]
    assert await agent.retrieve([query], ["camera"], doc_ids={"other-dept"}) == []
    assert await agent.retrieve([query], doc_ids=set()) == []


@pytest.mark.asyncio
async def test_chroma_sends_document_and_department_scope_with_limit():
    vectors = ChromaVectorStore.__new__(ChromaVectorStore)
    vectors._coll = Mock()
    vectors._coll.query.return_value = {"ids": [[]], "distances": [[]], "metadatas": [[]]}

    await vectors.search([1.0], top_k=1, dept_id="camera", doc_ids={"a", "b"})
    vectors._coll.query.assert_called_once_with(
        query_embeddings=[[1.0]], n_results=1,
        where={"$and": [{"dept_id": "camera"}, {"doc_id": {"$in": ["a", "b"]}}]},
    )
    vectors._coll.reset_mock()
    assert await vectors.search([1.0], doc_ids=set()) == []
    vectors._coll.query.assert_not_called()

async def test_scoped_shared_search_reads_only_eligible_rows():
    class CountingStore(MemoryStore):
        def __init__(self):
            super().__init__()
            self.materialized = {}

        async def find(self, collection, query=None, limit=0):
            rows = await super().find(collection, query, limit)
            self.materialized.setdefault(collection, []).extend(row["_id"] for row in rows)
            return rows

    store = CountingStore()
    vectors = MongoVectorStore(store)
    for name in ("manual", "unrelated"):
        await store.insert_document({"_id": name, "status": "active", "dept_id": "support"})
        chunk_id = name + ":0"
        await store.insert_chunks([{"_id": chunk_id, "doc_id": name, "dept_id": "support", "content": "settings"}])
        await vectors.add(chunk_id, [1.0], {"doc_id": name, "dept_id": "support"})
    await SharedBM25Index(store).search("settings", dept_id="support", doc_ids={"manual"})
    await vectors.search([1.0], dept_id="support", doc_ids={"manual"})
    assert store.materialized == {
        "documents": ["manual"], "chunks": ["manual:0"], "vector_embeddings": ["manual:0"],
    }
