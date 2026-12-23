import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.retrieval.applicability import ApplicabilityMap
from app.storage.store import MemoryStore


def load_map(tmp_path, monkeypatch, bindings, clarifications=()):
    path = tmp_path / "mapping.json"
    path.write_text(json.dumps({"bindings": bindings, "clarifications": clarifications}), encoding="utf-8-sig")
    monkeypatch.setenv("DOCUMENT_APPLICABILITY_PATH", str(path))
    return ApplicabilityMap.from_path(Settings(_env_file=None).document_applicability_path)


@pytest.fixture
def binding():
    return {
        "model": "Demo A1", "model_aliases": ["A1"],
        "version": "2.1", "department": "support", "file_name": "guide.html",
        "source": "Synthetic product catalogue, Demo A1, release 2.1",
    }


async def test_model_version_and_document_scope(tmp_path, monkeypatch, binding):
    mapping = load_map(tmp_path, monkeypatch, [
        binding,
        {**binding, "version": "2.10", "file_name": "later.html"},
        {**binding, "model": "Demo A10", "model_aliases": ["A10"], "file_name": "other.html"},
    ])
    store = MemoryStore()
    for doc_id, file_name, department, status in [
        ("guide", "guide.html", "support", "active"), ("old", "guide.html", "support", "archived"),
        ("private", "guide.html", "private", "active"), ("later", "later.html", "support", "active"),
        ("other", "other.html", "support", "active"), ("pending", "later.html", "support", "review"),
    ]:
        await store.insert_document({
            "_id": doc_id, "dept_id": department, "status": status, "source": {"file_name": file_name},
        })

    assert await mapping.resolve("我的Ｄｅｍｏ　Ａ１用 v2.10，怎么升级？", ["support"], store) == ["later"]
    assert await mapping.resolve("A10怎么升级？", ["support"], store) == ["other"]
    assert await mapping.resolve("版本2.1有哪些变化？", ["support"], store) == ["guide", "other"]
    assert await mapping.resolve("A1 新旧版本", ["support"], store) == ["guide", "later"]
    assert await mapping.resolve("A10 使用 2.10", ["support"], store) == []
    assert await mapping.resolve("A1 版本 2.1.3", ["support"], store) == []
    assert await mapping.resolve("A1", ["private"], store) == []
    assert await mapping.resolve("A1", [], store) == []
    assert await mapping.resolve("A100怎么升级？", ["support"], store) is None
    assert await mapping.resolve("版本2.1.3", ["support"], store) is None
    assert await ApplicabilityMap.from_path(None).resolve("A1", ["support"], store) is None


async def test_version_does_not_remove_an_independently_named_device(tmp_path, monkeypatch, binding):
    mapping = load_map(tmp_path, monkeypatch, [
        binding,
        {**binding, "version": "2.10", "file_name": "later.html"},
        {"model": "Print-X", "model_aliases": ["PX"], "department": "devices",
         "file_name": "printer.txt", "source": "Printer catalogue"},
    ])
    store = MemoryStore()
    for name, department in [("printer.txt", "devices"), ("guide.html", "support"), ("later.html", "support")]:
        await store.insert_document({
            "_id": name, "dept_id": department, "status": "active", "source": {"file_name": name},
        })

    query = "PX 和 A1 v2.10 同时失败"
    assert await mapping.resolve(query, None, store) == ["later.html", "printer.txt"]
    assert await mapping.resolve(query, ["support"], store) == ["later.html"]
    assert await mapping.resolve(query, ["devices"], store) == ["printer.txt"]
    assert await mapping.resolve("PX v2.10", None, store) == []
    assert await mapping.resolve("PX 和 A1 v9.99", None, store) == []
    await store.update_document("printer.txt", {"status": "archived"})
    assert await mapping.resolve(query, None, store) == ["later.html"]


async def test_version_only_binding_and_changed_file(tmp_path, monkeypatch):
    digest = "sha256:" + "a" * 64
    mapping = load_map(tmp_path, monkeypatch, [{
        "version": "Suite 2025", "version_aliases": ["2025版套件"], "department": "support",
        "file_name": "release.txt", "file_hash": digest, "source": "Synthetic release catalogue",
    }])
    store = MemoryStore()
    assert await mapping.resolve("打开2025版套件", ["support"], store) == []
    await store.insert_document({
        "_id": "release", "dept_id": "support", "status": "active",
        "source": {"file_name": "release.txt", "file_hash": digest},
    })
    assert await mapping.resolve("打开2025版套件", ["support"], store) == ["release"]
    await store.update_document("release", {"source": {"file_name": "release.txt", "file_hash": "changed"}})
    assert await mapping.resolve("打开2025版套件", ["support"], store) == []


@pytest.mark.parametrize("invalid", [{"source": " "}, {"model": None, "version": None}, {"versoin": "1"}])
def test_invalid_manifest_cannot_silently_drop_filters(tmp_path, monkeypatch, binding, invalid):
    with pytest.raises(ValidationError):
        load_map(tmp_path, monkeypatch, [{**binding, **invalid}])


async def test_topic_needs_distinct_visible_manuals(tmp_path, monkeypatch, binding):
    rule = {"terms": ["1000"], "models": ["Demo A1", "Demo A10"], "question": "打印机型号是什么？"}
    alternate = {**binding, "model": "Demo A10", "model_aliases": ["A10"], "file_name": "a10.html"}
    mapping = load_map(tmp_path, monkeypatch, [binding, alternate], [rule])
    store = MemoryStore()
    for name in ("guide.html", "a10.html"):
        await store.insert_document({
            "_id": name, "dept_id": "support", "status": "active", "source": {"file_name": name},
        })
    assert await mapping.clarification("显示1000了", ["support"], store) == rule["question"]
    assert await mapping.clarification("显示10001了", ["support"], store) is None
    assert await mapping.clarification("A1 显示1000", ["support"], store) is None
    assert await mapping.clarification("显示1000了", ["other"], store) is None
    ids, evidence = await mapping.resolve_with_evidence("型号是 A10", ["support"], store)
    assert ids == ["a10.html"]
    assert evidence == [{"doc_id": "a10.html", "model": "Demo A10", "version": "2.1",
                         "department": "support", "file_name": "a10.html", "source": binding["source"]}]
    assert mapping.matched_terms("型号是 A10") == {"models": ["Demo A10"], "versions": []}
    assert mapping.is_selector_reply("我用的是 A10，谢谢")
    assert mapping.is_selector_reply("型号是 A10")
    assert not mapping.is_selector_reply("A10 现在该怎么用？")
    assert mapping.selector_reply("型号是 专业版") == "unknown"
    assert mapping.selector_reply("型号有什么区别？") is None
    await store.update_document("a10.html", {"status": "archived"})
    assert await mapping.clarification("显示1000了", ["support"], store) is None
    same = load_map(tmp_path, monkeypatch, [binding, {**alternate, "file_name": "guide.html"}], [rule])
    assert await same.clarification("显示1000了", ["support"], store) is None


async def test_version_question_needs_distinct_visible_manuals(tmp_path, monkeypatch, binding):
    rule = {"terms": ["导出"], "models": ["Demo A1"], "versions": ["2.1", "2.10"], "question": "哪个版本？"}
    later = {**binding, "version": "2.10", "file_name": "new.html"}
    store = MemoryStore()
    for filename in ("guide.html", "new.html"):
        await store.insert_document({"_id": filename, "dept_id": "support", "status": "active",
                                     "source": {"file_name": filename}})
    mapping = load_map(tmp_path, monkeypatch, [binding, later], [rule])
    assert await mapping.clarification("A1怎样导出？", ["support"], store) == rule["question"]
    assert await mapping.clarification("其他软件怎样导出？", ["support"], store) is None
    assert await mapping.clarification("A1 v9.0 怎样导出？", ["support"], store) is None
    assert await mapping.clarification("A1怎样导出？", ["private"], store) is None
    unrestricted = load_map(tmp_path, monkeypatch, [binding, later], [{**rule, "models": []}])
    assert await unrestricted.clarification("怎样导出？", ["support"], store) == rule["question"]
    same = load_map(tmp_path, monkeypatch, [binding, {**later, "file_name": "guide.html"}], [rule])
    assert await same.clarification("A1怎样导出？", ["support"], store) is None
    await store.update_document("new.html", {"status": "archived"})
    assert await mapping.clarification("A1怎样导出？", ["support"], store) is None


@pytest.mark.parametrize(("unknown", "depts", "reply_depts"), [
    ("PX-999", ["support"], None),
    ("版本是 V9.3", ["dept_all"], ["dept_all"]),
    ("Demo-A1 v9.3", ["support"], ["support"]),
])
async def test_unregistered_followup_preserves_original_request_for_correction(fresh_container, unknown, depts, reply_depts):
    c = fresh_container
    manuals = Path(__file__).resolve().parents[1] / "evaluation" / "manuals"
    c.orchestrator.applicability = ApplicabilityMap.from_path(manuals / "applicability.json")
    for name in ["Demo-A1.html", "Demo-A10.html"]:
        await c.indexer.ingest(manuals / name, "support")
    session = "manual-followup"
    question = "随机附带的电池是什么型号？"
    initial = await c.orchestrator.answer(question, session, "student", depts)
    assert initial["verification"]["status"] == "clarification"

    no_match = await c.orchestrator.answer(unknown, session, "student", reply_depts)
    assert no_match["citations"] == []
    assert no_match["route"]["applicability"]["doc_ids"] == []
    assert "核对" in no_match["answer"]
    waiting = await c.working_memory.get_context(session)
    assert waiting["pending_question"]["query"] == question

    corrected = await c.orchestrator.answer("型号是 Demo-A10", session, "student")
    assert "Cell-28" in corrected["answer"] and "Cell-14" not in corrected["answer"]
    assert "pending_question" not in await c.working_memory.get_context(session)
    assert not await c.store.find("feedback", {"session_id": session, "signal": "follow_up"})
