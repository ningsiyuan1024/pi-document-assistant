"""Readiness follows the currently configured storage services."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI

from app.api.router import root_router
from app.deps import build_container


async def test_memory_mode_is_ready_without_services(settings):
    app = FastAPI()
    app.include_router(root_router)
    app.state.container = build_container(settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        result = await client.get("/readyz")
    assert result.status_code == 200
    assert result.json() == {"status": "ready"}


async def test_readiness_tracks_storage_loss_and_recovery(settings):
    app = FastAPI()
    app.include_router(root_router)
    container = build_container(settings.model_copy(update={"storage_mode": "mongo", "vector_backend": "mongo"}))
    app.state.container = container
    mongo_ping = AsyncMock(side_effect=ConnectionError("offline"))
    redis_ping = AsyncMock(side_effect=ConnectionError("offline"))
    container.mongo.db = SimpleNamespace(command=mongo_ping)
    container.session_store._redis = SimpleNamespace(ping=redis_ping)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        unavailable = await client.get("/readyz")
        assert unavailable.status_code == 503
        assert unavailable.json()["issues"] == ["mongodb", "redis"]
        assert (await client.get("/healthz")).status_code == 200
        mongo_ping.side_effect = None
        redis_ping.side_effect = None
        assert (await client.get("/readyz")).status_code == 200
