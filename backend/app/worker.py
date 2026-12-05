"""Shared document ingestion and feedback job handlers."""
from __future__ import annotations

from pathlib import Path


async def process(container, job):
    payload = job.get("payload") or {}
    if job["type"] == "ingest_document":
        path = Path(payload["path"])
        try:
            doc = await container.indexer.ingest(
                path, payload["dept_id"], payload["uploaded_by"],
                source_name=payload.get("original_name"),
            )
            relations = await container.conflict_detector.run_for_document(doc)
            review = await container.review_engine.create_review_order(doc)
            return {"document_id": doc["_id"], "relations": len(relations), "review_id": (review or {}).get("_id")}
        finally:
            path.unlink(missing_ok=True)
            try:
                path.parent.rmdir()
            except OSError:
                pass
    if job["type"] in {"feedback_received", "run_loop"}:
        async def progress(stage, detail):
            await container.job_queue.update_progress(job["_id"], {
                "stage": stage, "detail": detail,
            })

        result = await container.loop_engine.run_cycle(progress_callback=progress)
        result["memory_retention"] = await container.memory_retention.prune_expired()
        return result
    raise ValueError(f"未知作业类型: {job['type']}")


async def run_worker(container):
    while True:
        for job in await container.job_queue.next_jobs():
            try:
                result = await process(container, job)
            except Exception as exc:
                await container.job_queue.finish(job, "failed", {"error": str(exc)})
            else:
                await container.job_queue.finish(job, "completed", result)
