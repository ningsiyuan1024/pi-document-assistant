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
        self._tokens: dict[str, list[str]] = {}
        self._df: Counter = Counter()
        self._doc_len: dict[str, int] = {}
        self._avg_len: float = 0.0
        self._n: int = 0

    def index(self, docs: list[dict[str, Any]]) -> None:
        """docs: [{_id, content, dept_id, ...}]，全量重建索引。"""
        self._docs = {}
        self._tokens = {}
        self._df = Counter()
        self._doc_len = {}
        for d in docs:
            id_ = d["_id"]
            toks = document_tokens(d)
            if not toks:
                continue
            self._docs[id_] = d
            self._tokens[id_] = toks
            self._doc_len[id_] = len(toks)
            for t in set(toks):
                self._df[t] += 1
        self._n = len(self._docs)
        self._avg_len = sum(self._doc_len.values()) / max(self._n, 1)

    def add(self, doc: dict[str, Any]) -> None:
        """增量添加单篇（简单实现：直接加入并更新统计）。"""
        id_ = doc["_id"]
        toks = document_tokens(doc)
        if not toks:
            return
        self._docs[id_] = doc
        self._tokens[id_] = toks
        self._doc_len[id_] = len(toks)
        for t in set(toks):
            self._df[t] += 1
        self._n += 1
        self._avg_len = sum(self._doc_len.values()) / max(self._n, 1)

    def remove(self, doc_id: str) -> None:
        toks = self._tokens.pop(doc_id, [])
        for t in set(toks):
            self._df[t] -= 1
            if self._df[t] <= 0:
                del self._df[t]
        self._docs.pop(doc_id, None)
        self._doc_len.pop(doc_id, None)
        self._n = len(self._docs)
        self._avg_len = sum(self._doc_len.values()) / max(self._n, 1)

    def search(
        self, query: str, top_k: int = 10, dept_id: Optional[str] = None,
        *, doc_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        q_tokens = tokenize(query)
        if not q_tokens or self._n == 0:
            return []
        scores: dict[str, float] = {}
        qf = Counter(q_tokens)
        for t, qt in qf.items():
            df = self._df.get(t, 0)
            if df == 0:
                continue
            idf = math.log(1 + (self._n - df + 0.5) / (df + 0.5))
            for id_, toks in self._tokens.items():
                tf = toks.count(t)
                if tf == 0:
                    continue
                denom = tf + self.k1 * (1 - self.b + self.b * self._doc_len[id_] / max(self._avg_len, 1e-6))
                scores[id_] = scores.get(id_, 0.0) + idf * (tf * (self.k1 + 1)) / denom * qt

        # 先限定部门和文档范围，避免其他文档的高分结果挤掉候选。
        ranked = sorted(
            (
                (id_, score) for id_, score in scores.items()
                if (not dept_id or self._docs[id_].get("dept_id") == dept_id)
                and (doc_ids is None or self._docs[id_].get("doc_id") in doc_ids)
            ),
            key=lambda x: x[1],
            reverse=True,
        )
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
