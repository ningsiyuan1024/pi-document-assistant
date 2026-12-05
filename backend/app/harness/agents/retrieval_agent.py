"""Retrieval Agent：执行混合检索（BM25 + 向量 + Rerank），返回 top-k chunks。"""
from __future__ import annotations

from typing import Any, Optional

from app.llm.embeddings import EmbeddingClient
from app.retrieval.hybrid import HybridRetriever


class RetrievalAgent:
    def __init__(self, hybrid: HybridRetriever, embeddings: EmbeddingClient, store) -> None:
        self.hybrid = hybrid
        self.embeddings = embeddings
        self.store = store

    async def retrieve(
        self, queries: list[str], dept_ids: Optional[list[str]] = None, top_k: int | None = None,
        *, doc_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """跨改写和部门合并命中，每个片段保留最高分。"""
        limit = self.hybrid.top_k if top_k is None else top_k
        if not queries or limit <= 0 or doc_ids == set():
            return []
        dept_ids = dept_ids or [None]
        seen: dict[str, dict[str, Any]] = {}

        for query in dict.fromkeys(queries):
            vec = await self.embeddings.embed_query(query)
            for dept_id in dept_ids:
                if dept_id == "dept_all":
                    dept_id = None
                hits = await self.hybrid.retrieve(
                    query, vec, dept_id=dept_id, doc_ids=doc_ids, top_k=limit, store=self.store,
                )
                for h in hits:
                    id_ = h["id"]
                    if id_ not in seen or _score(h) > _score(seen[id_]):
                        seen[id_] = h

        return sorted(seen.values(), key=_score, reverse=True)[:limit]


def _score(hit: dict[str, Any]) -> float:
    return hit.get("rerank_score", hit.get("_rrf", hit.get("score", 0.0)))
