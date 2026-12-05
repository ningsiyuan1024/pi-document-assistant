"""Resolve a document pack into the exact inputs consumed by the indexer."""
from __future__ import annotations

import json
import os
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Annotated, Any, TypeVar

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.utils.file_hash import file_hash


MANIFEST_NAME = "document-pack.json"
SUFFIXES = frozenset({".txt", ".md", ".markdown", ".html", ".htm", ".docx", ".pdf"})
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Schema = TypeVar("Schema", bound=BaseModel)


class _Collection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: Text
    name: Text | None = None
    directories: list[Text] = Field(min_length=1)


class _Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int
    name: Text
    collections: list[_Collection] = Field(min_length=1)
    applicability: Text | None = None
    policy: Text | None = None


@dataclass(frozen=True)
class PackDocument:
    path: Path
    department: str
    source_name: str


@dataclass(frozen=True)
class DocumentPack:
    name: str
    departments: dict[str, str]
    documents: tuple[PackDocument, ...]
    applicability_path: Path | None
    policy_path: Path | None = None


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"重复 JSON 字段：{key}")
        result[key] = value
    return result


def _read(path: Path, schema: type[Schema]) -> Schema:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_keys)
        return schema.model_validate(data)
    except (ValueError, OSError) as exc:
        raise ValueError(f"{path}：{exc}") from exc


def _relative(root: Path, value: str) -> Path:
    windows = PureWindowsPath(value)
    if windows.drive or windows.root or "\\" in value or ".." in windows.parts:
        raise ValueError(f"路径须为包内相对路径，使用 / 分隔：{value}")
    path = root / value
    if path.resolve() != path or not path.is_relative_to(root):
        raise ValueError(f"资料路径须位于包内且不可经过链接：{value}")
    return path


def _raise_os_error(error: OSError) -> None:
    raise error


def _collection_documents(root: Path, manifest: _Manifest) -> tuple[dict[str, str], list[PackDocument]]:
    departments = {}
    documents = []
    directories = []
    for collection in manifest.collections:
        if collection.id == "dept_all":
            raise ValueError("dept_all 是跨集合检索的保留 ID，请选择其他集合 ID")
        if collection.id.casefold() in {key.casefold() for key in departments}:
            raise ValueError(f"重复集合 ID：{collection.id}")
        departments[collection.id] = collection.name or collection.id
        for value in collection.directories:
            directory = _relative(root, value)
            if not directory.is_dir():
                raise ValueError(f"找不到资料目录：{directory}")
            if any(directory.is_relative_to(d) or d.is_relative_to(directory) for d in directories):
                raise ValueError(f"集合目录重复或重叠：{value}")
            directories.append(directory)
            start = len(documents)
            for base, dirs, files in os.walk(directory, onerror=_raise_os_error):
                parent = Path(base)
                dirs[:] = sorted(d for d in dirs if not d.startswith(".") and (parent / d).resolve() == parent / d)
                for filename in sorted(files):
                    path = parent / filename
                    if (path.suffix.lower() in SUFFIXES and not filename.startswith(".")
                            and path.resolve() == path and path.is_file()):
                        documents.append(PackDocument(path, collection.id, path.relative_to(root).as_posix()))
            if len(documents) == start:
                raise ValueError(f"目录中没有可导入的文档：{directory}")
    return departments, documents


def _validate_sources(documents: list[PackDocument]) -> None:
    names = set()
    sizes = defaultdict(list)
    for doc in documents:
        key = (doc.department, doc.source_name.casefold())
        if key in names:
            raise ValueError(f"集合 {doc.department} 中文件路径重复：{doc.source_name}")
        names.add(key)
        sizes[(doc.department, doc.path.stat().st_size)].append(doc)
    # The indexer deduplicates by content within a department. Each advertised
    # source must survive import, so reject collisions before writing anything.
    for candidates in sizes.values():
        if len(candidates) < 2:
            continue
        hashes = {}
        for doc in candidates:
            digest = file_hash(doc.path)
            if digest in hashes:
                raise ValueError(f"集合 {doc.department} 中内容重复：{hashes[digest]}、{doc.source_name}")
            hashes[digest] = doc.source_name


def load_document_pack(path: str | Path) -> DocumentPack:
    """Load a directory or explicit pack JSON. No database, copying or indexing."""
    path = Path(path).resolve()
    if not path.exists():
        raise ValueError(f"找不到资料目录或清单：{path}")
    root = path if path.is_dir() else path.parent
    manifest_path = root / MANIFEST_NAME if path.is_dir() else path
    manifest = None
    if manifest_path.exists() or manifest_path.is_symlink():
        if manifest_path.suffix.lower() != ".json":
            raise ValueError(f"资料包清单须为 JSON 文件：{manifest_path}")
        manifest = _read(_relative(root, manifest_path.name), _Manifest)
        if manifest.version != 1:
            raise ValueError(f"不支持的资料包版本：{manifest.version}")
    explicit = manifest and manifest.applicability
    applicability = _relative(root, explicit or "applicability.json")
    if not explicit and not applicability.exists():
        applicability = None
    policy = _relative(root, manifest.policy) if manifest and manifest.policy else None
    bindings = []
    if applicability:
        from app.retrieval.applicability import Manifest as ApplicabilityManifest

        bindings = _read(applicability, ApplicabilityManifest).bindings
    try:
        if manifest:
            departments, documents = _collection_documents(root, manifest)
        else:
            by_name = defaultdict(set)
            for binding in bindings:
                by_name[binding.file_name].add(binding.department)
            documents = [
                PackDocument(p, dept, p.name)
                for p in sorted(root.iterdir()) if p.suffix.lower() in SUFFIXES and p.is_file() and p.resolve() == p
                for dept in sorted(by_name.get(p.name, {"support"}))
            ]
            departments = {doc.department: doc.department for doc in documents}
        if not documents:
            raise ValueError(f"目录中没有可导入的文档：{root}")
        documents.sort(key=lambda doc: (doc.department, doc.source_name))
        keys = {(doc.department, doc.source_name) for doc in documents}
        for binding in bindings:
            if (binding.department, binding.file_name) not in keys:
                raise ValueError(f"适用关系找不到对应的集合与文件：{binding.department}/{binding.file_name}")
        _validate_sources(documents)
        if policy:
            from app.policy_scope import PolicyManifest

            by_name = {(doc.department, doc.source_name): doc.path for doc in documents}
            for source in _read(policy, PolicyManifest).sources:
                path = by_name.get((source.department, source.file_name))
                if path is None or file_hash(path) != source.file_hash:
                    raise ValueError(f"制度规则找不到哈希匹配的文件：{source.department}/{source.file_name}")
    except OSError as exc:
        raise ValueError(f"读取资料包失败：{exc}") from exc
    return DocumentPack(manifest.name if manifest else root.name, departments, tuple(documents), applicability, policy)
