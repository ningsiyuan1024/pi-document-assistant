import json

import pytest

from app.document_pack import load_document_pack
from scripts import ingest_department_files as importer
from scripts.local_demo import create_local_app


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.fixture
def kit(tmp_path):
    for folder, content in [("policy", "借阅证有效期是一年。"), ("ops/archive", "办理归档请向值班员索取登记表。")]:
        directory = tmp_path / folder
        directory.mkdir(parents=True)
        (directory / "guide.txt").write_text(content, encoding="utf-8")
    return write_json(tmp_path / "document-pack.json", {
        "version": 1, "name": "资料室",
        "collections": [{"id": "library", "name": "图书馆", "directories": ["policy", "ops"]}],
    })


def test_pack_uses_relative_source_paths_and_named_departments(kit):
    pack = load_document_pack(kit)
    assert pack == load_document_pack(kit.parent)
    assert pack.name == "资料室"
    assert pack.departments == {"library": "图书馆"}
    assert pack.applicability_path is None
    assert [(d.department, d.source_name) for d in pack.documents] == [
        ("library", "ops/archive/guide.txt"), ("library", "policy/guide.txt"),
    ]
    assert all(d.path == kit.parent / d.source_name for d in pack.documents)


@pytest.mark.parametrize(("change", "error"), [
    ({"version": 2}, "版本"),
    ({"version": True}, "version"),
    ({"collections": [{"id": "dept_all", "directories": ["policy"]}]}, "保留 ID"),
    ({"typo": None}, "typo"),
    ({"collections": [{"id": "dept", "directories": ["../"]}]}, "相对路径"),
    ({"collections": [{"id": "dept", "directories": ["C:/outside"]}]}, "相对路径"),
    ({"collections": [{"id": "dept", "directories": ["ops", "ops/archive"]}]}, "重叠"),
    ({"collections": [{"id": "dept", "directories": ["ops"]}, {"id": "Dept", "directories": ["policy"]}]}, "重复集合"),
    ({"collections": [{"id": "dept", "directories": ["typo"]}]}, "找不到资料目录"),
    ({"applicability": "missing.json"}, "missing.json"),
])
def test_manifest_errors_name_the_problem(kit, change, error):
    data = json.loads(kit.read_text(encoding="utf-8"))
    write_json(kit, {**data, **change})
    with pytest.raises(ValueError, match=error):
        load_document_pack(kit.parent)


def test_pack_rejects_duplicate_json_keys(kit):
    kit.write_text('{"version": 2, "version": 1}', encoding="utf-8")
    with pytest.raises(ValueError, match="重复 JSON 字段：version"):
        load_document_pack(kit)


def test_pack_validates_binding_department_and_qualified_source_name(kit):
    path = kit.parent / "map.json"
    manifest = json.loads(kit.read_text(encoding="utf-8"))
    write_json(kit, {**manifest, "applicability": path.name})
    binding = {"model": "A-15", "file_name": "policy/guide.txt", "source": "文件目录", "department": "library"}
    write_json(path, {"bindings": [binding]})
    assert load_document_pack(kit).applicability_path == path
    for change in [{"file_name": "guide.txt"}, {"department": "wrong"}]:
        write_json(path, {"bindings": [{**binding, **change}]})
        with pytest.raises(ValueError, match="找不到对应的集合与文件"):
            load_document_pack(kit)


def test_same_content_requires_distinct_collections(kit):
    a = kit.parent / "ops/archive/guide.txt"
    a.write_bytes((kit.parent / "policy/guide.txt").read_bytes())
    with pytest.raises(ValueError, match="内容重复"):
        load_document_pack(kit)
    write_json(kit, {"version": 1, "name": "资料室", "collections": [
        {"id": "operations", "directories": ["ops"]}, {"id": "policy", "directories": ["policy"]},
    ]})
    assert list(load_document_pack(kit).departments) == ["operations", "policy"]


async def test_persistent_and_local_entry_points_import_same_pack(kit, fresh_container, monkeypatch):
    monkeypatch.setattr(importer, "build_container", lambda _: fresh_container)
    assert await importer.main(pack=str(kit)) == 0
    assert await importer.main(base=str(kit.parent)) == 0
    expected = {("library", "ops/archive/guide.txt"), ("library", "policy/guide.txt")}

    async def check(store):
        documents = await store.list_documents(status="active")
        assert len(documents) == 2
        assert {(d["dept_id"], d["source"]["file_name"]) for d in documents} == expected
        assert (await store.get_department("library"))["name"] == "图书馆"

    await check(fresh_container.store)
    app = create_local_app(kit.parent)
    async with app.router.lifespan_context(app):
        await check(app.state.container.store)


async def test_dept_id_still_imports_top_level_files_only(kit, fresh_container, monkeypatch):
    (kit.parent / "readme.txt").write_text("资料室指南。", encoding="utf-8")
    monkeypatch.setattr(importer, "build_container", lambda _: fresh_container)
    assert await importer.main(base=str(kit.parent), dept_id="archive") == 0
    documents = await fresh_container.store.list_documents(status="active")
    assert [(d["dept_id"], d["source"]["file_name"]) for d in documents] == [("archive", "readme.txt")]


async def test_persistent_pack_detects_previously_imported_content_with_another_name(kit, fresh_container, monkeypatch):
    monkeypatch.setattr(importer, "build_container", lambda _: fresh_container)
    await fresh_container.indexer.ingest(kit.parent / "policy/guide.txt", "library", source_name="old.txt")
    assert await importer.main(pack=str(kit)) == 1
    docs = await fresh_container.store.list_documents(dept_id="library", status="active")
    assert {d["source"]["file_name"] for d in docs} == {"old.txt", "ops/archive/guide.txt"}
