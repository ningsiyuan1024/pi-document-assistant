"""重复文件与版本链测试。"""
from __future__ import annotations

import pytest

from app.pipeline.indexer import DuplicateDocumentError


@pytest.mark.asyncio
async def test_duplicate_and_version_chain(fresh_container, tmp_path):
    c = fresh_container
    first = tmp_path / "制度.txt"
    first.write_text("第一章 总则\n第一条 原版本规定。", encoding="utf-8")
    d1 = await c.indexer.ingest(first, "dept_test")
    assert d1["version"] == "1.0"
    with pytest.raises(DuplicateDocumentError):
        await c.indexer.ingest(first, "dept_test")

    first.write_text("第一章 总则\n第一条 新版本规定已经更新。", encoding="utf-8")
    d2 = await c.indexer.ingest(first, "dept_test")
    assert d2["version"] == "1.1"
    assert d2["supersedes"] == d1["_id"]
    assert (await c.store.get_document(d1["_id"]))["status"] == "archived"
    assert (await c.store.get_document(d2["_id"]))["status"] == "active"

@pytest.mark.asyncio
async def test_same_heading_in_independent_manuals(fresh_container, tmp_path):
    c = fresh_container
    path = tmp_path / "upload.html"
    async def upload(name, text):
        path.write_text(f"<html><head><title>充电</title></head><body><h1>充电</h1><p>{text}</p></body></html>", encoding="utf-8")
        return await c.indexer.ingest(path, "support", source_name=name)

    first = await upload("model-a.html", "型号 A 的第一版手册。")
    other = await upload("model-b.html", "型号 B 的手册。")
    updated = await upload("model-a.html", "型号 A 的第二版手册。")
    active = await c.store.list_documents(dept_id="support", status="active")
    assert {d["_id"] for d in active} == {other["_id"], updated["_id"]}
    assert updated["supersedes"] == first["_id"]
    assert updated["version"] == "1.1"
    assert other["supersedes"] is None
