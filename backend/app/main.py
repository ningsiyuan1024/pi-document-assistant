"""文枢后端入口（FastAPI）。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from prometheus_client import generate_latest
from starlette.responses import HTMLResponse, Response

from app import __version__
from app.worker import run_worker
from app.api.router import api_router, root_router
from app.config import Settings, get_settings
from app.deps import build_container
from app.utils.logging import get_logger, setup_logging
from app.loop.default_skills import seed_default_skills

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = app.state.settings
    setup_logging(settings.log_level)
    container = build_container(settings)
    app.state.container = container
    worker = None

    try:
        await container.vector_store.connect()
        # 连接外部依赖（memory 模式跳过）
        if container.mongo is not None:
            try:
                await container.mongo.connect()
            except Exception as exc:  # noqa: BLE001
                logger.error("MongoDB 连接失败: %s", exc)
        if hasattr(container.session_store, "connect"):
            try:
                await container.session_store.connect()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Redis 连接失败(%s)，依赖 Redis 的请求暂不可用", exc)

        await container.rule_engine.seed_defaults()
        await container.hook_engine.seed_defaults()
        seeded_skills = await seed_default_skills(container.store)
        if seeded_skills:
            logger.info("已创建 %d 个可执行基线 Skills", seeded_skills)
        await container.auth.seed_users()
        await _backfill_departments(container)

        if settings.vector_backend not in {"mongo", "milvus"}:
            await _rebuild_local_indexes(container)

        logger.info("%s 启动完成 (storage=%s)", settings.app_name, settings.storage_mode)
        if settings.storage_mode == "memory":
            worker = asyncio.create_task(run_worker(container))
        yield
    finally:
        if worker is not None:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
        if container.mongo is not None:
            await container.mongo.close()
        if hasattr(container.session_store, "close"):
            await container.session_store.close()
        await container.vector_store.close()
        await container.pi_runtime.close()
        logger.info("应用已关闭")


async def _rebuild_local_indexes(container) -> None:
    try:
        chunks = await container.store.list_active_chunks()
        for chunk in chunks:
            container.bm25.add(chunk)
        vectors = await container.embeddings.embed([chunk["content"] for chunk in chunks])
        for chunk, vector in zip(chunks, vectors):
            await container.vector_store.add(
                chunk["embedding_id"], vector,
                {"doc_id": chunk["doc_id"], "dept_id": chunk["dept_id"], "chunk_index": chunk["chunk_index"]},
            )
        logger.info("重建本地检索索引: %d chunks", len(chunks))
    except Exception as exc:  # noqa: BLE001
        logger.warning("重建检索索引失败(%s)，检索可能不完整", exc)


async def _backfill_departments(container) -> None:
    """为已存在的部门补充 loop_phase / review_stats / fade_out 字段（幂等）。"""
    from datetime import datetime, timezone

    try:
        for dept in await container.store.list_departments():
            changed = False
            if "loop_phase" not in dept:
                dept["loop_phase"] = "human_in_loop"
                changed = True
            if "review_stats" not in dept:
                dept["review_stats"] = {"total": 0, "correct": 0, "accuracy": 0.0}
                changed = True
            if "admin_users" not in dept:
                dept["admin_users"] = []
                changed = True
            if changed:
                dept["updated_at"] = datetime.now(timezone.utc).isoformat()
                await container.store.upsert_department(dept)
        logger.info("部门 Loop 阶段字段回填完成")
    except Exception as exc:  # noqa: BLE001
        logger.warning("部门字段回填失败: %s", exc)


def create_app(settings: Settings, *, lifespan_context=lifespan, reader_html: str | None = None) -> FastAPI:
    app = FastAPI(title=settings.app_name, version=__version__, lifespan=lifespan_context)
    app.state.settings = settings
    origins = settings.cors_origin_list
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials="*" not in origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(root_router)
    app.include_router(api_router)

    @app.get("/metrics")
    async def metrics():
        return Response(content=generate_latest(), media_type="text/plain; version=0.0.4")

    @app.get("/")
    async def index(request: Request):
        if reader_html is not None and "text/html" in request.headers.get("accept", ""):
            return HTMLResponse(reader_html, headers={"Vary": "Accept"})
        return {"app": settings.app_name, "docs": "/docs", "health": "/healthz"}

    return app


app = create_app(get_settings())
