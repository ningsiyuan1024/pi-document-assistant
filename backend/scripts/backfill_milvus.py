"""Populate the configured Milvus collection from active MongoDB chunks."""
from __future__ import annotations

import asyncio

from app.config import get_settings
from app.deps import build_container
from app.retrieval.milvus_store import MilvusVectorStore

_EMBEDDING_BATCH_SIZE = 64


async def main() -> None:
    settings = get_settings()
    if settings.vector_backend != "milvus":
        raise ValueError("Set VECTOR_BACKEND=milvus before running the backfill")
    container = build_container(settings)
    assert container.mongo is not None and isinstance(container.vector_store, MilvusVectorStore)
    try:
        await container.mongo.connect()
        await container.vector_store.connect()
        count = 0
        for doc in await container.store.list_documents(status="active"):
            chunks = await container.store.list_chunks_by_doc(doc["_id"])
            for offset in range(0, len(chunks), _EMBEDDING_BATCH_SIZE):
                batch = chunks[offset:offset + _EMBEDDING_BATCH_SIZE]
                vectors = await container.embeddings.embed([chunk["content"] for chunk in batch])
                if len(vectors) != len(batch):
                    raise RuntimeError("Embedding provider returned an unexpected number of vectors")
                await container.vector_store.add_many([
                    (chunk["_id"], vector, {
                        "doc_id": doc["_id"], "dept_id": doc["dept_id"], "chunk_index": chunk["chunk_index"],
                    })
                    for chunk, vector in zip(batch, vectors)
                ])
                count += len(batch)
        print(f"Milvus backfill upserted {count} active chunks")
    finally:
        await container.vector_store.close()
        await container.mongo.close()


if __name__ == "__main__":
    asyncio.run(main())
