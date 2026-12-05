"""混合检索：BM25 + 向量，RRF（倒数排名融合）后可选重排。"""
from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any, Optional

from app.retrieval.bm25 import BM25Index
from app.retrieval.reranker import Reranker
from app.retrieval.vector_store import VectorStore
if TYPE_CHECKING:
    from app.storage.store import DataStore

RRF_K = 60.0


class HybridRetriever:
    def __init__(
        self,
        bm25: BM25Index,
        vector_store: VectorStore,
        reranker: Reranker,
        bm25_top: int = 20,
        vector_top: int = 20,
        top_k: int = 5,
    ) -> None:
        self.bm25 = bm25
        self.vector_store = vector_store
        self.reranker = reranker
        self.bm25_top = bm25_top
        self.vector_top = vector_top
        self.top_k = top_k

    async def retrieve(
        self, query: str, query_vec: list[float], dept_id: Optional[str] = None,
        *, doc_ids: set[str] | None = None, top_k: int | None = None, store: DataStore | None = None,
    ) -> list[dict[str, Any]]:
        limit = self.top_k if top_k is None else top_k
        if limit <= 0 or doc_ids == set():
            return []
        bm25_hits = self.bm25.search(query, top_k=max(limit, self.bm25_top), dept_id=dept_id, doc_ids=doc_ids)
        if inspect.isawaitable(bm25_hits):
            bm25_hits = await bm25_hits
        vector_hits = await self.vector_store.search(
            query_vec, top_k=max(limit, self.vector_top), dept_id=dept_id, doc_ids=doc_ids,
        )
        fused: dict[str, dict[str, Any]] = {}

        def _add(hit: dict[str, Any], rank: int) -> None:
            id_ = hit["id"]
            if id_ not in fused:
                fused[id_] = dict(hit)
                fused[id_]["_rrf"] = 0.0
            fused[id_]["_rrf"] += 1.0 / (RRF_K + rank + 1)

        for rank, h in enumerate(bm25_hits):
            _add(h, rank)
        for rank, h in enumerate(vector_hits):
            _add(h, rank)

        if not fused:
            return []
        candidates = sorted(fused.values(), key=lambda x: x["_rrf"], reverse=True)
        # 两路都排第一时 RRF 达到 2/(K+1)。归一化后才能与 [0, 1] 的词面覆盖率相加。
        for hit in candidates:
            hit["fusion_score"] = hit["_rrf"] / (2 / (RRF_K + 1))
        if store is not None:
            # 索引仅提供排名，正文和溯源字段全部从事实存储读取。
            evidence = await store.active_evidence_by_id(list(fused), dept_id, doc_ids)
            candidates = [
                {
                    **evidence[hit["id"]],
                    "id": hit["id"],
                    "score": hit["score"],
                    "_rrf": hit["_rrf"],
                    "fusion_score": hit["fusion_score"],
                }
                for hit in candidates if hit["id"] in evidence
            ]
        texts = [hit for hit in candidates if hit.get("content")]
        ranked = await self.reranker.rerank(query, texts, top_k=limit) if texts else []
        # 独立索引调用方可只存向量元数据。保留其命中，但不能把空正文发送给重排服务。
        if store is None and len(ranked) < limit:
            ranked.extend(hit for hit in candidates if not hit.get("content"))
        return ranked[:limit]
