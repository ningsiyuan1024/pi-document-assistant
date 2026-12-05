"""测试混合检索（内存向量 + BM25 + 启发式重排）。"""
from __future__ import annotations

import pytest

from app.retrieval.bm25 import BM25Index
from app.retrieval.hybrid import HybridRetriever
from app.retrieval.reranker import HeuristicReranker
from app.retrieval.vector_store import MemoryVectorStore
from app.storage.store import MemoryStore


@pytest.mark.asyncio
async def test_hybrid_retrieve(embeddings):
    bm25 = BM25Index()
    vs = MemoryVectorStore()
    docs = [
        {"_id": "c1", "doc_id": "d1", "dept_id": "dept_jwc", "chunk_index": 0, "content": "本科生选课管理办法规定选课时间。"},
        {"_id": "c2", "doc_id": "d2", "dept_id": "dept_jwc", "chunk_index": 0, "content": "退课应当在开课后两周内申请。"},
        {"_id": "c3", "doc_id": "d3", "dept_id": "dept_cwc", "chunk_index": 0, "content": "学费缴纳方式与时间安排。"},
    ]
    bm25.index(docs)
    vecs = await embeddings.embed([d["content"] for d in docs])
    for d, v in zip(docs, vecs):
        await vs.add(d["_id"], v, {"doc_id": d["doc_id"], "dept_id": d["dept_id"]})

    hybrid = HybridRetriever(bm25=bm25, vector_store=vs, reranker=HeuristicReranker(), top_k=3)
    query_vec = await embeddings.embed_query("选课时间是什么时候")
    hits = await hybrid.retrieve("选课时间是什么时候", query_vec)
    assert hits, "应返回检索结果"
    assert hits[0]["id"] in {"c1", "c2", "c3"}


@pytest.mark.asyncio
async def test_vector_store_cosine(embeddings):
    vs = MemoryVectorStore()
    v = await embeddings.embed(["本科生选课管理办法"])
    await vs.add("a", v[0], {"dept_id": "dept_jwc"})
    hits = await vs.search(v[0], top_k=1)
    assert hits and hits[0]["id"] == "a"
    assert hits[0]["score"] > 0.9


@pytest.mark.asyncio
async def test_retrieval_hydrates_vector_only_hit_and_filters_archived(embeddings):
    from app.harness.agents.retrieval_agent import RetrievalAgent

    store = MemoryStore()
    bm25 = BM25Index()
    vs = MemoryVectorStore()
    hybrid = HybridRetriever(bm25=bm25, vector_store=vs, reranker=HeuristicReranker(), top_k=5)
    agent = RetrievalAgent(hybrid, embeddings, store)
    for doc_id, status in (("active-doc", "active"), ("old-doc", "archived")):
        await store.insert_document({"_id": doc_id, "dept_id": "dept_jwc", "title": doc_id, "status": status})
        chunk = {
            "_id": f"{doc_id}:0", "doc_id": doc_id, "dept_id": "dept_jwc",
            "chunk_index": 0, "content": "研究生开题报告不少于五千字", "keywords": ["开题"],
            "section_path": [], "section_title": "要求",
        }
        await store.insert_chunks([chunk])
        vector = await embeddings.embed_query(chunk["content"])
        await vs.add(chunk["_id"], vector, {"doc_id": doc_id, "dept_id": "dept_jwc", "chunk_index": 0})
    hits = await agent.retrieve(["研究生开题报告不少于五千字"], ["dept_jwc"], top_k=5)
    assert len(hits) == 1
    assert hits[0]["doc_id"] == "active-doc"
    assert hits[0]["content"]


@pytest.mark.asyncio
async def test_offline_manual_demo():
    from scripts.demo_manuals import check_manuals

    assert await check_manuals()


async def test_reranker_receives_only_active_authorized_source_text(embeddings):
    from app.harness.agents.retrieval_agent import RetrievalAgent

    class RecordingReranker:
        received = []

        async def rerank(self, query, candidates, top_k):
            self.received.extend((c["id"], c.get("content")) for c in candidates)
            return candidates[:top_k]

    store = MemoryStore()
    vectors = MemoryVectorStore()
    reranker = RecordingReranker()
    agent = RetrievalAgent(HybridRetriever(BM25Index(), vectors, reranker), embeddings, store)
    for name, dept, status in [
        ("archived", "printer", "archived"), ("foreign", "billing", "active"), ("manual", "printer", "active"),
    ]:
        await store.insert_document({"_id": name, "dept_id": dept, "status": status})
        await store.insert_chunks([{"_id": name, "doc_id": name, "dept_id": dept, "content": name + " source text"}])
        # Simulate stale vector metadata after the document was archived or moved.
        await vectors.add(name, [1.0], {"doc_id": name, "dept_id": "printer"})
    result = await agent.retrieve(["printer instructions"], ["printer"], top_k=1)
    assert reranker.received == [("manual", "manual source text")]
    assert [c["id"] for c in result] == ["manual"]


async def test_explicit_top_k_and_best_score_across_rewrites(embeddings):
    from app.harness.agents.retrieval_agent import RetrievalAgent

    class QueryReranker:
        async def rerank(self, query, candidates, top_k):
            for hit in candidates:
                hit["rerank_score"] = 2 if hit.get("content") == query else 1
            return sorted(candidates, key=lambda hit: -hit["rerank_score"])[:top_k]

    store = MemoryStore()
    vectors = MemoryVectorStore()
    hybrid = HybridRetriever(BM25Index(), vectors, QueryReranker(), bm25_top=1, vector_top=1, top_k=1)
    agent = RetrievalAgent(hybrid, embeddings, store)
    for id_ in ("a", "b", "c"):
        await store.insert_document({"_id": id_, "status": "active", "dept_id": "printer"})
        await store.insert_chunks([{"_id": id_, "doc_id": id_, "dept_id": "printer", "content": id_}])
        await vectors.add(id_, [1.0], {"doc_id": id_, "dept_id": "printer"})

    hits = await agent.retrieve(["first query", "c"], ["printer"], top_k=3)
    assert [h["id"] for h in hits] == ["c", "a", "b"]


async def test_hybrid_ranking_is_independent_of_unrelated_department_size():
    bm25, vectors, store = BM25Index(), MemoryVectorStore(), MemoryStore()
    for name, content, vector in [
        ("manual", "Reset the PIN by pressing the blue key for five seconds.", [0.8, 0.6]),
        ("decoy", "Yellow light.", [1.0, 0.0]),
    ]:
        await store.insert_document({"_id": name, "dept_id": "support", "status": "active"})
        chunk = {"_id": name, "doc_id": name, "dept_id": "support", "content": content}
        bm25.add(chunk)
        await store.insert_chunks([chunk])
        await vectors.add(name, vector, {"doc_id": name, "dept_id": "support"})
    hybrid = HybridRetriever(bm25, vectors, HeuristicReranker())
    for extra in range(6):
        hits = await hybrid.retrieve("PIN", [1.0, 0.0], "support", store=store)
        assert hits[0]["id"] == "manual"
        bm25.add({"_id": f"extra{extra}", "dept_id": "other", "content": "shipping box"})


async def test_unrequested_article_number_has_no_bonus():
    reranker = HeuristicReranker()
    candidates = [{"content": "说明"}, {"content": "第六条 说明"}]
    generic = await reranker.rerank("说明", candidates)
    assert generic[0]["rerank_score"] == generic[1]["rerank_score"]
    specific = await reranker.rerank("第六条", candidates)
    assert specific[0]["content"] == "第六条 说明"
