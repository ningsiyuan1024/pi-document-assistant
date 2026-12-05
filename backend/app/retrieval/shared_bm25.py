"""Process-local BM25 acceleration backed by a fresh shared-store snapshot."""
from __future__ import annotations

import asyncio
from collections import Counter, OrderedDict
from datetime import datetime
from typing import Any, NamedTuple

from app.retrieval.bm25 import BM25Index, SharedBM25Index

_MAX_DOCUMENT_FIELD_LENGTH = 1024


class DocumentKey(NamedTuple):
    doc_id: str
    dept_id: str
    title: str
    version: str
    file_name: str
    file_hash: str
    updated_at: str
    chunk_count: int


SnapshotKey = tuple[DocumentKey, ...]


def _snapshot_key(documents: list[dict[str, Any]], max_documents: int, max_chunks: int) -> SnapshotKey | None:
    if len(documents) > max_documents:
        return None
    keys = []
    for document in documents:
        source = document.get("source") or {}
        updated_at = document.get("updated_at")
        if not isinstance(updated_at, (str, datetime)):
            return None
        doc_id = document["_id"]
        dept_id = document.get("dept_id")
        version = document.get("version")
        file_name = source.get("file_name")
        file_hash = source.get("file_hash")
        updated_at = str(updated_at)
        if any(
            not isinstance(value, str) or not value or len(value) > _MAX_DOCUMENT_FIELD_LENGTH
            for value in (doc_id, dept_id, version, file_name, file_hash, updated_at)
        ):
            return None
        title = document.get("title") or ""
        chunk_count = document.get("chunk_count")
        if (
            not isinstance(title, str) or len(title) > _MAX_DOCUMENT_FIELD_LENGTH
            or type(chunk_count) is not int or chunk_count <= 0
        ):
            return None
        keys.append(DocumentKey(doc_id, dept_id, title, version, file_name, file_hash, updated_at, chunk_count))
    if sum(key.chunk_count for key in keys) > max_chunks:
        return None
    return tuple(sorted(keys))


class CachedSharedBM25Index(SharedBM25Index):
    """Bounded scoped ranking snapshots. Mongo remains the authority for every returned chunk."""

    def __init__(
        self, store, k1: float = 1.5, b: float = 0.75, *, max_scopes: int = 8,
        max_documents: int = 256, max_chunks: int = 1024, max_characters: int = 300_000,
    ) -> None:
        super().__init__(store, k1, b)
        self._max_scopes = max_scopes
        self._max_documents = max_documents
        self._max_chunks = max_chunks
        self._max_characters = max_characters
        self._cache: OrderedDict[SnapshotKey, tuple[BM25Index, int, int]] = OrderedDict()
        self._cached_chunks = 0
        self._cached_characters = 0
        self._build_lock = asyncio.Lock()

    def _cached(self, key: SnapshotKey | None) -> BM25Index | None:
        if key is not None and (entry := self._cache.get(key)):
            self._cache.move_to_end(key)
            return entry[0]
        return None

    def _retain(self, key: SnapshotKey, index: BM25Index, chunks: int, characters: int) -> None:
        while (
            len(self._cache) >= self._max_scopes
            or self._cached_chunks + chunks > self._max_chunks
            or self._cached_characters + characters > self._max_characters
        ):
            _, (_, old_chunks, old_characters) = self._cache.popitem(last=False)
            self._cached_chunks -= old_chunks
            self._cached_characters -= old_characters
        self._cache[key] = (index, chunks, characters)
        self._cached_chunks += chunks
        self._cached_characters += characters

    def _build_index(self, chunks: list[dict[str, Any]]) -> BM25Index:
        rows = [
            {key: chunk[key] for key in ("_id", "doc_id", "dept_id", "content", "source_name") if key in chunk}
            for chunk in chunks
        ]
        index = BM25Index(self.k1, self.b)
        index.index(rows)
        for row in rows:
            # The retained index supplies ranks and scope metadata, never source text.
            row.pop("content", None)
        return index

    async def _build(self, chunks: list[dict[str, Any]]) -> BM25Index:
        task = asyncio.create_task(asyncio.to_thread(self._build_index, chunks))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Let the current builder finish before another request gets the build lock.
            await task
            raise

    async def search(
        self, query: str, top_k: int = 10, dept_id: str | None = None,
        *, doc_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        if top_k <= 0 or doc_ids == set():
            return []
        documents = await self.store.list_active_index_documents(dept_id, doc_ids=doc_ids)
        if not documents:
            return []
        key = _snapshot_key(documents, self._max_documents, self._max_chunks)
        index = self._cached(key)
        if index is not None:
            return await asyncio.to_thread(index.search, query, top_k, dept_id, doc_ids=doc_ids)

        async with self._build_lock:
            documents = await self.store.list_active_index_documents(dept_id, doc_ids=doc_ids)
            if not documents:
                return []
            key = _snapshot_key(documents, self._max_documents, self._max_chunks)
            index = self._cached(key)
            if index is None:
                chunks = await self.store.list_active_chunks(dept_id, doc_ids=doc_ids)
                index = await self._build(chunks)
                characters = sum(len(c.get("content", "")) + len(c.get("source_name", "")) for c in chunks)
                if key is not None and characters <= self._max_characters and Counter(c["doc_id"] for c in chunks) == {
                    document.doc_id: document.chunk_count for document in key
                }:
                    after = await self.store.list_active_index_documents(dept_id, doc_ids=doc_ids)
                    if _snapshot_key(after, self._max_documents, self._max_chunks) == key:
                        self._retain(key, index, len(chunks), characters)
            return await asyncio.to_thread(index.search, query, top_k, dept_id, doc_ids=doc_ids)
