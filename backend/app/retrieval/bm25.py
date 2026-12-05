"""BM25 关键词检索（jieba 中文分词 + 纯 Python 实现，无外部索引依赖）。"""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any, Optional

from app.utils.logging import get_logger

logger = get_logger(__name__)


def tokenize(text: str) -> list[str]:
    """中文分词 + 英文小写分词。"""
    text = text.lower()
    tokens: list[str] = []
    try:
        import jieba  # 延迟导入

        tokens = [t for t in jieba.cut(text) if t.strip()]
    except ImportError:
        tokens = re.findall(r"[\u4e00-\u9fff]|[a-z0-9]+", text)
        for run in re.findall(r"[\u4e00-\u9fff]+", text):
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
    # 过滤纯标点/空白
    tokens = [t for t in tokens if t.strip() and not re.fullmatch(r"[\W_]+", t)]
    # 保留带连字符的完整型号，避免把 X-H1 和 X-H10 当作同一前缀。
    tokens.extend(t for t in re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)+", text) if any(c.isdigit() for c in t))
    return tokens


def document_tokens(doc: dict[str, Any]) -> list[str]:
    return tokenize(doc.get("content", "")) + tokenize(doc.get("source_name", ""))


class BM25Index:
    """BM25 检索器，支持按部门过滤。"""

    def __init__(self, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self._docs: dict[str, dict[str, Any]] = {}  # id -> {content, dept_id, ...}
        self._postings: dict[str, dict[str, int]] = {}
        self._terms_by_doc: dict[str, tuple[str, ...]] = {}
        self._doc_len: dict[str, int] = {}
        self._total_len = 0

    @property
    def document_count(self) -> int:
        return len(self._docs)

    def index(self, docs: list[dict[str, Any]]) -> None:
        """docs: [{_id, content, dept_id, ...}]，全量重建索引。"""
        self._docs.clear()
        self._postings.clear()
        self._terms_by_doc.clear()
        self._doc_len.clear()
        self._total_len = 0
        for doc in docs:
            self.add(doc)

    def add(self, doc: dict[str, Any]) -> None:
        """Insert or replace one passage and its term frequencies."""
        id_ = doc["_id"]
        toks = document_tokens(doc)
        if id_ in self._docs:
            self.remove(id_)
        if not toks:
            return
        frequencies = Counter(toks)
        self._docs[id_] = doc
        self._terms_by_doc[id_] = tuple(frequencies)
        self._doc_len[id_] = len(toks)
        self._total_len += len(toks)
        for term, frequency in frequencies.items():
            self._postings.setdefault(term, {})[id_] = frequency

    def remove(self, doc_id: str) -> None:
        for term in self._terms_by_doc.pop(doc_id, ()):
            postings = self._postings[term]
            del postings[doc_id]
            if not postings:
                del self._postings[term]
        self._docs.pop(doc_id, None)
        self._total_len -= self._doc_len.pop(doc_id, 0)

    def search(
        self, query: str, top_k: int = 10, dept_id: Optional[str] = None,
        *, doc_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        q_tokens = tokenize(query)
        count = self.document_count
        if not q_tokens or not count or top_k <= 0 or doc_ids == set():
            return []
        avg_len = self._total_len / count
        scores: dict[str, float] = {}
        qf = Counter(q_tokens)
        for t, qt in qf.items():
            postings = self._postings.get(t)
            if not postings:
                continue
            df = len(postings)
            idf = math.log(1 + (count - df + 0.5) / (df + 0.5))
            for id_, tf in postings.items():
                doc = self._docs[id_]
                if (dept_id and doc.get("dept_id") != dept_id) or (doc_ids is not None and doc.get("doc_id") not in doc_ids):
                    continue
                denom = tf + self.k1 * (1 - self.b + self.b * self._doc_len[id_] / avg_len)
                scores[id_] = scores.get(id_, 0.0) + idf * (tf * (self.k1 + 1)) / denom * qt

        # 先限定部门和文档范围，避免其他文档的高分结果挤掉候选。
        ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
        out = []
        for id_, score in ranked[:top_k]:
            doc = self._docs[id_]
            out.append({"id": id_, "score": float(score), **doc})
        return out


class SharedBM25Index:
    """从共享存储读取 active chunks 的无状态词法检索。"""

    def __init__(self, store, k1: float = 1.5, b: float = 0.75) -> None:
        self.store = store
        self.k1 = k1
        self.b = b

    def index(self, docs: list[dict[str, Any]]) -> None:
        return None

    def add(self, doc: dict[str, Any]) -> None:
        return None

    def remove(self, doc_id: str) -> None:
        return None

    async def search(
        self, query: str, top_k: int = 10, dept_id: Optional[str] = None,
        *, doc_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        transient = BM25Index(k1=self.k1, b=self.b)
        transient.index(await self.store.list_active_chunks(dept_id, doc_ids=doc_ids))
        return transient.search(query, top_k=top_k, dept_id=dept_id, doc_ids=doc_ids)
