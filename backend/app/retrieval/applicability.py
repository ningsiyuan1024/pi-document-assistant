"""根据有出处的型号与软件版本映射选择已生效的文档。"""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Annotated, Collection, Iterable, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.storage.store import DataStore


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_EXPLICIT_VERSION = re.compile(r"(?:(?:版本|version|固件)\s*[:：]?\s*v?\s*|(?<![a-z0-9])v)\d+(?:\.\d+)*")
_DASHES = str.maketrans("‐‑–−", "----")
# 型号或版本式短回复，例如 PX-900、9.4.1。仅在上一轮追问时使用。
_IDENTIFIER = re.compile(r"(?<![a-z0-9])(?=[a-z0-9._-]*\d)[a-z0-9]+(?:[._-][a-z0-9]+)*(?![a-z0-9])")
_LABELED_REPLY = re.compile(
    r"(?:我(?:的|用的)?|设备|软件|产品|打印机|相机)*(?:型号|机型|版本)(?:是|为|\s*:|\s+)\s*[\w.-]+(?: [a-z0-9.-]+)*[。.!]?"
)
_REPLY_WORDS = re.compile(
    r"(?:[\s:，,。.!！、/()（）]|我的?|使用|用的?|的是|型号|机型|打印机|设备|相机|软件|版本|是|为|谢谢|"
    r"说错了|更正|其实|改为|换成|应该是|sorry|actually|correction|model|version|it is|i use|my|is)+"
)


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: Text | None = None
    model_aliases: list[Text] = Field(default_factory=list)
    version: Text | None = None
    version_aliases: list[Text] = Field(default_factory=list)
    department: Text
    file_name: Text
    file_hash: Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")] | None = None
    source: Text

    @model_validator(mode="after")
    def validate_selectors(self):
        if not (self.model or self.version):
            raise ValueError("每条映射至少需要一个 model 或 version")
        if (self.model_aliases and not self.model) or (self.version_aliases and not self.version):
            raise ValueError("别名需要对应的 model 或 version")
        return self


class Clarification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    terms: list[Text] = Field(min_length=1)
    models: list[Text] = Field(default_factory=list)
    versions: list[Text] = Field(default_factory=list)
    question: Text

    def choice(self, model: str | None, version: str | None) -> str | None:
        if self.models and model not in self.models:
            return None
        if self.versions:
            return version if version in self.versions else None
        return model


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bindings: list[Binding]
    clarifications: list[Clarification] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_clarifications(self):
        known = {binding.model for binding in self.bindings}
        for rule in self.clarifications:
            if not set(rule.models) <= known:
                raise ValueError("追问规则中的 model 未配置")
            options = set(rule.versions or rule.models)
            available = {rule.choice(b.model, b.version) for b in self.bindings}
            if len(options) < 2 or not options <= available:
                raise ValueError("追问规则需要至少两个不同的已配置型号或版本")
        return self


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(text.translate(_DASHES).split())


class _Terms:
    def __init__(self, entries: Iterable[tuple[str, list[str]]], *, versions: bool = False):
        self.canonical: dict[str, set[str]] = defaultdict(set)
        for value, aliases in entries:
            for label in (value, *aliases):
                term = _normalize(label)
                self.canonical[term].add(value)
                if versions and re.fullmatch(r"\d+(?:\.\d+)+", term):
                    self.canonical["v" + term].add(value)

        # 同一位置优先读取完整名称，例如 "Pro Max" 与 "Pro"。
        alternatives = "|".join(re.escape(t) for t in sorted(self.canonical, key=len, reverse=True))
        self.pattern = None
        if alternatives:
            self.pattern = re.compile(rf"(?<![a-z0-9_-])(?<!\d\.)({alternatives})(?![a-z0-9_]|[-.][a-z0-9])")

    def matches(self, query: str) -> list[re.Match]:
        if self.pattern is None:
            return []
        return list(self.pattern.finditer(query))

    def match(self, query: str) -> set[str]:
        return {value for match in self.matches(query) for value in self.canonical[match[0]]}


class ApplicabilityMap:
    def __init__(self, bindings: list[Binding], clarifications: Iterable[Clarification] = ()):
        self.bindings = bindings
        self.models = _Terms((b.model, b.model_aliases) for b in bindings if b.model)
        self.versions = _Terms(((b.version, b.version_aliases) for b in bindings if b.version), versions=True)
        self.clarifications = [(rule, _Terms((term, []) for term in rule.terms)) for rule in clarifications]

    @classmethod
    def from_path(cls, path: str | Path | None) -> ApplicabilityMap:
        if not path:
            return cls([])
        data = Path(path).read_text(encoding="utf-8-sig")
        manifest = Manifest.model_validate_json(data)
        return cls(manifest.bindings, manifest.clarifications)

    def matched_terms(self, query: str) -> dict[str, list[str]]:
        normalized = _normalize(query)
        return {"models": sorted(self.models.match(normalized)), "versions": sorted(self.versions.match(normalized))}

    def _matching_bindings(self, models: Collection[str], versions: Collection[str]) -> list[Binding]:
        candidates = [b for b in self.bindings if not models or b.model in models]
        if not versions:
            return candidates
        exact = [b for b in candidates if b.version in versions]
        if len(models) > 1 and set(versions) == {b.version for b in exact}:
            # All requested versions belong to named products. Also keep the
            # other named products whose manuals have no version dimension.
            versioned_models = {b.model for b in candidates if b.version is not None}
            exact.extend(b for b in candidates if b.model not in versioned_models)
        return exact

    def refers_to_previous(self, query: str) -> bool:
        text = _normalize(query)
        if not re.match(r"^(?:那(?:么|我|接下来|接着|现在|还|要|怎么|如果)|接着|然后|刚才|上述|"
                        r"继续|那[，, ]|这个(?:操作|设置)|这样的话|what about|and (?:then|if)|in that case)", text):
            return False
        if any(self.matched_terms(text).values()) or _EXPLICIT_VERSION.search(text):
            return False
        # A new or undocumented product identifier must not inherit the old product's manual.
        return not any(re.search(r"[a-z]", match[0]) for match in _IDENTIFIER.finditer(text))

    def subject_text(self, query: str) -> str:
        """Strip known selectors so a product name alone cannot support an excerpt."""
        text = _normalize(query.partition("\n上一轮问题：")[0].partition("\n补充条件：")[0])
        for terms in (self.models, self.versions):
            if terms.pattern is not None:
                text = terms.pattern.sub(" ", text)
        return text

    def corrected_input(self, query: str) -> str:
        """For an explicit 'not A, it is B' edit, route only the replacement."""
        change = re.fullmatch(
            r"\s*(?:(?:我?说错了|更正|sorry|correction)\s*[，,:：]?\s*)?"
            r"(?:不是|并非|not\s+)(.+?)[，,；;]\s*"
            r"(?:而是|是|应该是|it's\s+|it is\s+)?(.+?)\s*",
            query, re.IGNORECASE,
        )
        if not change or not self.selector_reply(change[1].strip()):
            return query
        replacement = change[2].strip()
        if self.selector_reply(replacement) or any(self.matched_terms(replacement).values()):
            return replacement
        return query

    def is_selector_reply(self, query: str) -> bool:
        return self.selector_reply(query) == "known"

    def selector_reply(self, query: str) -> Literal["known", "unknown"] | None:
        normalized = _normalize(query)
        matches = self.models.matches(normalized) + self.versions.matches(normalized)
        remaining = list(normalized)
        for match in matches:
            remaining[match.start():match.end()] = " " * len(match[0])
        remainder = "".join(remaining)
        if matches and _REPLY_WORDS.fullmatch(remainder):
            return "known"
        remainder, unknown_count = _IDENTIFIER.subn(" ", remainder)
        if (unknown_count and _REPLY_WORDS.fullmatch(remainder)) or _LABELED_REPLY.fullmatch(normalized):
            return "unknown"
        return None

    async def resolve(self, query: str, dept_ids: list[str] | None, store: DataStore) -> list[str] | None:
        """None 表示未识别限定条件；空列表表示已限定但没有可用的文件。"""
        ids, _ = await self.resolve_with_evidence(query, dept_ids, store)
        return ids

    async def resolve_with_evidence(
        self, query: str, dept_ids: list[str] | None, store: DataStore
    ) -> tuple[list[str] | None, list[dict]]:
        terms = self.matched_terms(query)
        models, versions = terms["models"], terms["versions"]
        if not models and not versions:
            return None, []
        if models and not versions and _EXPLICIT_VERSION.search(_normalize(query)):
            return [], []

        bindings = self._matching_bindings(models, versions)
        rows = await self._visible_bindings(bindings, dept_ids, store)
        evidence = [
            {"doc_id": doc_id, "model": b.model, "version": b.version, "department": b.department,
             "file_name": b.file_name, "source": b.source}
            for doc_id, b in rows
        ]
        return sorted({doc_id for doc_id, _ in rows}), evidence

    async def evidence(self, query: str, dept_ids: list[str] | None, store: DataStore) -> list[dict]:
        _, evidence = await self.resolve_with_evidence(query, dept_ids, store)
        return evidence

    async def _visible_bindings(
        self, bindings: Iterable[Binding], dept_ids: list[str] | None, store: DataStore
    ) -> list[tuple[str, Binding]]:
        files: dict[str, dict[str, list[Binding]]] = defaultdict(lambda: defaultdict(list))
        for binding in bindings:
            if dept_ids is None or binding.department in dept_ids:
                files[binding.department][binding.file_name].append(binding)

        rows = []
        for department, by_name in files.items():
            for document in await store.list_documents(dept_id=department, status="active"):
                source = document.get("source") or {}
                for binding in by_name.get(source.get("file_name"), []):
                    if binding.file_hash is None or binding.file_hash == source.get("file_hash"):
                        rows.append((document["_id"], binding))
        return rows

    async def clarification(
        self, query: str, dept_ids: list[str] | None, store: DataStore, *, evidence: list[dict] | None = None
    ) -> str | None:
        normalized = _normalize(query)
        models = self.models.match(normalized)
        versions = self.versions.match(normalized)
        rules = []
        for rule, topics in self.clarifications:
            if not topics.match(normalized):
                continue
            if rule.versions:
                if versions or _EXPLICIT_VERSION.search(normalized):
                    continue
                if rule.models and not models.intersection(rule.models):
                    continue
            elif models:
                continue
            rules.append(rule)
        if not rules:
            return None
        if evidence is None:
            bindings = (b for b in self._matching_bindings(models, versions)
                        if any(rule.choice(b.model, b.version) for rule in rules))
            rows = await self._visible_bindings(bindings, dept_ids, store)
            evidence = [{"doc_id": id_, "model": b.model, "version": b.version} for id_, b in rows]
        for rule in rules:
            groups: dict[str, set[str]] = defaultdict(set)
            for row in evidence:
                choice = rule.choice(row["model"], row["version"])
                if choice is not None:
                    groups[choice].add(row["doc_id"])
            if len({frozenset(ids) for ids in groups.values()}) > 1:
                return rule.question
        return None
