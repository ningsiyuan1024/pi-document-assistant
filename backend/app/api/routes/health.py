"""Service liveness and storage readiness."""
from __future__ import annotations

import asyncio
from typing import Awaitable, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.retrieval.milvus_store import MilvusVectorStore

router = APIRouter(tags=["health"])


@router.get("/healthz")
async def healthz():
    return {"status": "ok"}


async def _probe(name: str, ping: Callable[[], Awaitable[None]]) -> str | None:
    try:
        await asyncio.wait_for(ping(), timeout=1.0)
    except Exception:
        return name
    return None


@router.get("/readyz")
async def readyz(request: Request):
    container = request.app.state.container
    probes = []
    if container.mongo is not None:
        probes.extend((
            _probe("mongodb", container.mongo.ping),
            _probe("redis", container.session_store.ping),
        ))
    if isinstance(container.vector_store, MilvusVectorStore):
        probes.append(_probe("milvus", container.vector_store.ping))
    issues = [name for name in await asyncio.gather(*probes) if name]
    if issues:
        return JSONResponse(status_code=503, content={"status": "not_ready", "issues": issues})
    return {"status": "ready"}
