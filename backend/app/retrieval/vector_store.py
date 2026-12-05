"""内存、Mongo、Chroma 和 Milvus 向量存储。

接口统一：add / search / delete_by_doc。
"""
from __future__ import annotations

import math

import numpy as np
from typing import TYPE_CHECKING, Any, Optional

from app.utils.logging import get_logger

if TYPE_CHECKING:
    from app.config import Settings

logger = get_logger(__name__)


class VectorStore:
    """向量存储接口。"""

    async def connect(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def add(self, id_: str, vector: list[float], metadata: dict[str, Any]) -> None: ...
    async def search(
        self, vector: list[float], top_k: int = 10, dept_id: Optional[str] = None,
        *, doc_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]: ...
    async def delete_by_doc(self, doc_id: str) -> None: ...
    async def count(self) -> int: ...


class MemoryVectorStore(VectorStore):
    """内存向量库：cosine 相似度（向量需已归一化；未归一化时自动归一）。"""

    def __init__(self) -> None:
        self._vecs: dict[str, np.ndarray] = {}
        self._meta: dict[str, dict[str, Any]] = {}

    async def add(self, id_: str, vector: list[float], metadata: dict[str, Any]) -> None:
        self._vecs[id_] = self._normalize(vector)
        self._meta[id_] = dict(metadata)

    async def search(
        self, vector: list[float], top_k: int = 10, dept_id: Optional[str] = None,
        *, doc_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        q = self._normalize(vector)
        scores: list[tuple[float, str]] = []
        for id_, v in self._vecs.items():
            meta = self._meta[id_]
            if dept_id and meta.get("dept_id") != dept_id:
                continue
            if doc_ids is not None and meta.get("doc_id") not in doc_ids:
                continue
            scores.append((self._dot(q, v), id_))
        scores.sort(key=lambda x: x[0], reverse=True)
        out = []
        for score, id_ in scores[:top_k]:
            out.append({"id": id_, "score": float(score), **self._meta[id_]})
        return out

    async def delete_by_doc(self, doc_id: str) -> None:
        for id_ in [i for i, m in self._meta.items() if m.get("doc_id") == doc_id]:
            self._vecs.pop(id_, None)
            self._meta.pop(id_, None)

    async def count(self) -> int:
        return len(self._vecs)

    @staticmethod
    def _normalize(vector: list[float]) -> np.ndarray:
        values = np.asarray(vector, dtype=np.float64)
        return values / (np.linalg.norm(values) or 1.0)

    @staticmethod
    def _dot(a: np.ndarray, b: np.ndarray) -> float:
        # Older local indexes may mix dimensions. Preserve their shared-prefix score.
        if a.size != b.size:
            length = min(a.size, b.size)
            a, b = a[:length], b[:length]
        return float(np.dot(a, b))


class ChromaVectorStore(VectorStore):
    """Chroma 实现（可选，需 chromadb）。"""

    def __init__(self, collection_name: str = "wenshu_chunks") -> None:
        import chromadb  # 延迟导入

        self._client = chromadb.PersistentClient(path="./chroma_data")
        self._coll = self._client.get_or_create_collection(name=collection_name, metadata={"hnsw:space": "cosine"})

    async def add(self, id_: str, vector: list[float], metadata: dict[str, Any]) -> None:
        self._coll.upsert(ids=[id_], embeddings=[vector], metadatas=[metadata])

    async def search(
        self, vector: list[float], top_k: int = 10, dept_id: Optional[str] = None,
        *, doc_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        where = {"dept_id": dept_id} if dept_id else None
        if doc_ids is not None:
            if not doc_ids:
                return []
            doc_filter = {"doc_id": {"$in": sorted(doc_ids)}}
            where = {"$and": [where, doc_filter]} if where else doc_filter
        res = self._coll.query(query_embeddings=[vector], n_results=top_k, where=where)
        out = []
        ids = res.get("ids", [[]])[0]
        dists = res.get("distances", [[]])[0]
        metas = res.get("metadatas", [[]])[0]
        for id_, dist, meta in zip(ids, dists, metas):
            out.append({"id": id_, "score": float(1.0 - dist), **(meta or {})})
        return out

    async def delete_by_doc(self, doc_id: str) -> None:
        self._coll.delete(where={"doc_id": doc_id})

    async def count(self) -> int:
        return self._coll.count()


class MongoVectorStore(VectorStore):
    """MongoDB 共享向量存储。

    适用于当前 MVP/中小数据量，所有部门 Pod 共享同一份向量与版本状态；
    可通过配置切换到独立的 Milvus 候选索引。
    """

    def __init__(self, store) -> None:
        self.store = store

    async def add(self, id_: str, vector: list[float], metadata: dict[str, Any]) -> None:
        await self.store.upsert("vector_embeddings", {
            "_id": id_, "vector": self._normalize(vector), **metadata,
        })

    async def search(
        self, vector: list[float], top_k: int = 10, dept_id: Optional[str] = None,
        *, doc_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        if doc_ids == set():
            return []
        query: dict[str, Any] = {"dept_id": dept_id} if dept_id else {}
        if doc_ids is not None:
            query["doc_id"] = {"$in": sorted(doc_ids)}
        rows = await self.store.find("vector_embeddings", query)
        normalized = self._normalize(vector)
        scored = [
            (self._dot(normalized, row.get("vector") or []), row) for row in rows
        ]
        scored.sort(key=lambda item: item[0], reverse=True)
        return [
            {"id": row["_id"], "score": float(score), **{k: v for k, v in row.items() if k not in {"_id", "vector"}}}
            for score, row in scored[:top_k]
        ]

    async def delete_by_doc(self, doc_id: str) -> None:
        for row in await self.store.find("vector_embeddings", {"doc_id": doc_id}):
            await self.store.delete("vector_embeddings", row["_id"])

    async def count(self) -> int:
        return await self.store.count("vector_embeddings")

    @staticmethod
    def _normalize(v: list[float]) -> list[float]:
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    @staticmethod
    def _dot(a: list[float], b: list[float]) -> float:
        return sum(x * y for x, y in zip(a, b))


def build_vector_store(backend: str, store=None, *, settings: Settings | None = None) -> VectorStore:
    if backend == "milvus":
        from app.retrieval.milvus_store import MilvusVectorStore

        if settings is None or settings.storage_mode != "mongo":
            raise ValueError("VECTOR_BACKEND=milvus requires STORAGE_MODE=mongo")
        if settings.embedding_dim <= 0 or (
            settings.embedding_provider == "hash" and settings.embedding_dim < 128
        ):
            raise ValueError("EMBEDDING_DIM must match the embedding model output for Milvus")
        return MilvusVectorStore(
            settings.milvus_uri, settings.milvus_collection, settings.embedding_dim, settings.milvus_timeout,
            token=settings.milvus_token.get_secret_value(),
        )
    if backend == "mongo" and store is not None:
        return MongoVectorStore(store)
    if backend == "chroma":
        try:
            return ChromaVectorStore()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Chroma 初始化失败(%s)，回退内存向量库", exc)
    return MemoryVectorStore()
