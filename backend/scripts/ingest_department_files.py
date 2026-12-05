"""按资料包清单、指定部门或学校部门目录导入文档。"""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from app.config import get_settings
from app.deps import build_container
from app.document_pack import MANIFEST_NAME, SUFFIXES, PackDocument, load_document_pack
from app.pipeline.indexer import DuplicateDocumentError
from app.utils.file_hash import file_hash

DEPT_MAP = {
    "教务处": "dept_jwc",
    "学生处": "dept_xsc",
    "财务处": "dept_cwc",
    "人事处": "dept_rsc",
    "后勤": "dept_hqaq",
    "研究生院": "dept_yjsy",
    "中法学院": "dept_zfxy",
    "安全保卫": "dept_hqaq",
}

BASE_CANDIDATES = ["../department_files", "/app/department_files", "department_files"]


def resolve_base(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    return next((Path(p).resolve() for p in BASE_CANDIDATES if Path(p).is_dir()),
                Path(BASE_CANDIDATES[0]).resolve())


def resolve_dept(path: Path) -> str:
    for part in path.parts:
        for key, dept_id in DEPT_MAP.items():
            if key in part:
                return dept_id
    return "dept_all"


async def main(base: str = "", dept_id: str | None = None, *, pack: str | None = None) -> int:
    directory = resolve_base(base)
    if pack is not None and (base or dept_id):
        print("--pack 不能与 --base 或 --dept-id 同用")
        return 1
    manifest = directory / MANIFEST_NAME
    plan = None
    if pack is not None or (not dept_id and (manifest.exists() or manifest.is_symlink())):
        try:
            plan = load_document_pack(pack if pack is not None else directory)
        except ValueError as exc:
            print(exc)
            return 1
        documents, departments = plan.documents, plan.departments
    else:
        if not directory.is_dir():
            print(f"目录不存在: {directory}")
            return 1
        candidates = directory.iterdir() if dept_id else directory.rglob("*")
        files = sorted(p for p in candidates if p.is_file() and p.suffix.lower() in SUFFIXES)
        documents = [PackDocument(p, dept_id or resolve_dept(p), p.name) for p in files]
        departments = {dept_id: dept_id} if dept_id else {}
        if not documents:
            print(f"未找到可导入文档: {directory}")
            return 1

    print(f"发现 {len(documents)} 个文档待导入")
    settings = get_settings()
    if plan is not None:
        settings = settings.model_copy(update={"document_applicability_path": str(plan.applicability_path or "")})
    container = build_container(settings)
    imported = skipped = failed = 0
    try:
        await container.vector_store.connect()
        if container.mongo is not None:
            await container.mongo.connect()
        for target, name in departments.items():
            if await container.store.get_department(target) is None:
                await container.store.upsert_department({"_id": target, "name": name})

        for item in documents:
            target, source = item.department, item.source_name
            try:
                doc = await container.indexer.ingest(item.path, dept_id=target, source_name=source, uploaded_by="seed")
                await container.conflict_detector.run_for_document(doc)
                print(f"[ok] {source} -> {target} ({doc['chunk_count']} chunks)")
                imported += 1
            except DuplicateDocumentError as exc:
                if plan is not None:
                    active = await container.store.list_documents(dept_id=target, status="active")
                    digest = file_hash(item.path)
                    sources = (d.get("source") or {} for d in active)
                    if not any(s.get("file_name") == source and s.get("file_hash") == digest for s in sources):
                        print(f"[fail] {target}/{source} 的内容已用于其他文件或历史版本：{exc}")
                        failed += 1
                        continue
                print(f"[skip] {source}: {exc}")
                skipped += 1
            except Exception as exc:
                print(f"[fail] {source}: {exc}")
                failed += 1
    finally:
        await container.vector_store.close()
        if container.mongo is not None:
            await container.mongo.close()

    print(f"完成: 导入 {imported}，已有 {skipped}，失败 {failed}")
    return int(failed > 0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--base", default="", help="文档所在目录")
    group.add_argument("--pack", help="资料包目录或清单 JSON 文件")
    parser.add_argument("--dept-id", help="与 --base 配合，只导入顶层文件并归入指定部门")
    args = parser.parse_args()
    if args.pack and args.dept_id:
        parser.error("--pack 与 --dept-id 不可同时使用")
    raise SystemExit(asyncio.run(main(args.base, args.dept_id, pack=args.pack)))
