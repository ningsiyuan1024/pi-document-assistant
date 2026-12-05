"""Redis Stream worker：处理异步文档入库、Loop 唤醒等作业。"""
from __future__ import annotations

import asyncio

from app.config import get_settings
from app.deps import build_container
from app.retrieval.milvus_store import MilvusVectorStore
from app.utils.logging import setup_logging
from app.worker import run_worker


async def main():
    settings = get_settings()
    setup_logging(settings.log_level)
    container = build_container(settings)
    if isinstance(container.vector_store, MilvusVectorStore) and container.vector_store.is_local:
        raise ValueError("The async worker requires a shared Milvus endpoint, not a Milvus Lite file")
    try:
        await container.vector_store.connect()
        if container.mongo is not None:
            await container.mongo.connect()
        if hasattr(container.session_store, "connect"):
            await container.session_store.connect()
        await run_worker(container)
    finally:
        if container.mongo is not None:
            await container.mongo.close()
        if hasattr(container.session_store, "close"):
            await container.session_store.close()
        await container.vector_store.close()
        await container.pi_runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
