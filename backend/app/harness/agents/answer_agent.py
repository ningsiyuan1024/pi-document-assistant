"""Answer Agent：基于检索 chunks 生成带引用的答案，遵守 Rules 硬约束。"""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any, Optional

from app.retrieval.applicability import ApplicabilityMap
from app.retrieval.bm25 import tokenize
from app.harness.base import Answer, Citation, Intent
from app.harness.agents.excerpt_evidence import supporting_excerpts
from app.llm.client import ChatMessage, LLMClient
from app.utils.logging import get_logger
from app.integrations.pi_runtime import PiAgentRuntimeClient

logger = get_logger(__name__)

_CONTACT_FIELDS = {
    "email": r"(?:电子邮(?:箱|件地址)|邮箱(?:地址)?|e-?mail(?: address)?)",
    "phone": r"(?:热线|电话|分机)(?:电话)?(?:号码|号)?|phone(?: number)?|hotline(?: number)?",
}


def contact_lookup(query: str) -> str | None:
    """Classify direct requests for a contact value; procedural questions take the normal path."""
    question = query.partition("\n")[0].strip().rstrip("?？。").strip()
    for field, term in _CONTACT_FIELDS.items():
        if re.search(rf"(?:{term})(?:是|为|有)?(?:多少|什么|哪个|几号)$", question, re.I):
            return field
        if re.search(rf"\b(?:what(?:'s| is)|which is|give me)\b.{{0,100}}\b(?:{term})$", question, re.I):
            return field
    return None


def has_contact_value(text: str, field: str) -> bool:
    term = _CONTACT_FIELDS[field]
    if re.search(rf"(?:未设|没有|未提供|不提供|无)(?:立)?(?:[\u4e00-\u9fff]{{0,5}})(?:{term})", text, re.I):
        return True
    if field == "email":
        return bool(re.search(r"[a-z0-9_.+%-]+@[a-z0-9.-]+\.[a-z]{2,}", text, re.I))
    # A short extension is evidence only next to a contact label. Dates, amounts
    # and ticket numbers in related paragraphs cannot fill a phone-number field.
    return bool(re.search(
        rf"(?:{term}|tel\.?|extension|拨打|致电|联系号码)\s*(?:为|是)?\s*[:：]?\s*"
        r"(?:\+?\d[\d ()（）-]{1,25}\d)(?!\d)", text, re.I))

ANSWER_PROMPT = """你是文档助手"文枢"。请基于给定的参考资料回答用户问题。

【必须遵守的规则】
{rules}

【回答要求】
- 只依据给定资料回答，不得编造；若资料中无明确答案，明确回答"现有文档未提供明确答案"。
- 每句关键结论后以 [来源1] 形式标注引用编号。
- 对操作续问，先沿用用户已经说明的条件，再给出有原文支持的最小下一步。需要维持某个条件时写清该条件；仅列当前方法的步骤。
- 使用简洁、准确的中文，必要时分点说明。

【参考资料】
{chunks}

用户问题：{query}
"""


class AnswerAgent:
    def __init__(
        self, llm: LLMClient, store, pi_runtime: PiAgentRuntimeClient | None = None,
        timeout: float = 5.0, *, applicability: ApplicabilityMap | None = None, strict_excerpts: bool = False,
    ) -> None:
        self.llm = llm
        self.store = store
        self.pi_runtime = pi_runtime
        self.timeout = timeout
        self.applicability = applicability
        self.strict_excerpts = strict_excerpts

    async def generate(
        self,
        query: str,
        chunks: list[dict[str, Any]],
        rules: list[dict[str, Any]] | None = None,
        intent: Optional[Intent] = None,
        user_prefs: Optional[dict[str, Any]] = None,
        extra_instructions: str = "",
        memory_context: str = "",
    ) -> Answer:
        rules = rules or []
        rules_text = "\n".join(f"- {r.get('content', '')}" for r in rules) or "- 必须引用来源"
        if extra_instructions:
            rules_text += "\n" + extra_instructions
        if memory_context:
            rules_text += "\n以下记忆仅用于理解上下文和回答风格，不能作为事实依据或引用来源：\n" + memory_context[:2400]
        if not chunks:
            return Answer(content="现有文档未提供明确答案。", origin="no_evidence")

        chunks = self._code_sections(query, chunks)
        chunks_text, citations = self._format_chunks(chunks)
        origin = "model"
        try:
            prompt = ANSWER_PROMPT.format(rules=rules_text, chunks=chunks_text, query=query)
            content = None
            if self.pi_runtime is not None:
                content = await self.pi_runtime.run_text(
                    "answer", "你是文档助手，回答严谨、有据可依。", prompt,
                    allowed_tools=[], timeout_seconds=self.timeout,
                )
            if not content:
                messages = [
                    ChatMessage.system("你是文档助手，回答严谨、有据可依。"),
                    ChatMessage.user(prompt),
                ]
                content = await self.llm.complete(messages, temperature=0.2)
        except Exception as exc:  # noqa: BLE001
            logger.warning("答案生成 LLM 失败(%s)，回退原文拼接", exc)
            chunks = self._excerpt_candidates(query, chunks)
            if not chunks:
                return Answer(content="现有文档未提供与问题主题相符的原文。", origin="no_evidence")
            chunks = self._excerpt_passages(query, chunks)
            if not chunks:
                message = "现有文档未提供所问联系方式。" if contact_lookup(query) else "现有文档未提供足以回答该问题的原文。"
                return Answer(content=message, origin="no_evidence")
            excerpts, citations = self._format_chunks(chunks)
            content = "检索到的文档原文：\n" + excerpts
            origin = "excerpt"

        dept_ids = sorted({c["dept_id"] for c in chunks if c.get("dept_id")})
        return Answer(content=content, citations=citations, dept_ids=dept_ids, confidence=0.7, origin=origin)

    def _excerpt_candidates(self, query: str, chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # A lexical check is appropriate for quoting text while the model is offline.
        subject = self.applicability.subject_text(query) if self.applicability else query.casefold()
        fillers = {
            "什么", "多少", "怎样", "怎么", "如何", "哪个", "哪些", "哪里", "是否", "需要", "请问",
            "可以", "应该", "这个", "是什么", "是多少", "型号", "版本", "说明", "文档",
            "what", "which", "where", "when", "how", "the", "is", "are", "my", "to", "of", "in",
            "for", "does", "do", "can", "please", "model", "version",
        }
        words = {t for t in tokenize(subject) if len(t) > 1 and t not in fillers}
        if not words:
            return chunks
        return [
            chunk for chunk in chunks
            if words.intersection(tokenize(chunk.get("section_title", "") + " " + chunk.get("content", "")))
        ]

    @staticmethod
    def _code_sections(query: str, chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Prefer an explicitly requested code's own page over incidental mentions."""
        identifiers = re.findall(r"(?<![a-z0-9_.-])[a-z0-9]+(?:[-.][a-z0-9]+)*(?![a-z0-9_.-])", query, re.I)
        codes = set(re.findall(
            r"(?:报错|错误(?:代?码)?|故障(?:代?码)?|支持代码|error(?:\s+code)?|fault(?:\s+code)?)"
            r"[\s:#：]*([a-z0-9]+(?:[-.][a-z0-9]+)*)", query, re.I,
        ))
        if len(codes) != 1:
            return chunks
        code = codes.pop()
        if not any(c.isdigit() for c in code) or any(t.isdecimal() and t != code for t in identifiers):
            return chunks
        token = re.compile(rf"(?<![a-z0-9_.-]){re.escape(code)}(?![a-z0-9_.-])", re.I)

        def location(chunk):
            return chunk.get("doc_id"), (chunk.get("metadata") or {}).get("page")

        pages = set()
        for chunk in chunks:
            doc_id, page = location(chunk)
            if not doc_id or page is None:
                continue
            first_line = chunk.get("content", "").partition("\n")[0]
            headings = [chunk.get("section_title") or "", first_line]
            if any(len(title) <= 80 and token.search(title) for title in headings):
                pages.add((doc_id, page))
        if not pages or {doc for doc, _ in pages} != {chunk.get("doc_id") for chunk in chunks}:
            return chunks
        return [chunk for chunk in chunks if location(chunk) in pages]

    def _format_chunks(self, chunks: list[dict[str, Any]]) -> tuple[str, list[Citation]]:
        lines: list[str] = []
        citations: list[Citation] = []
        for i, c in enumerate(chunks, start=1):
            lines.append(f"[来源{i}] {c.get('content', '')}")
            citations.append(
                Citation(
                    doc_id=c.get("doc_id", ""),
                    doc_title=c.get("doc_title", c.get("section_title", "")),
                    dept_id=c.get("dept_id", ""),
                    chunk_index=c.get("chunk_index", 0),
                    section_path=c.get("section_path", []),
                    snippet=c.get("content", ""),
                )
            )
        return "\n\n".join(lines), citations

    def _excerpt_passages(self, query: str, chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Rank whole paragraphs and table rows. PDF line breaks are layout, so keep their chunks intact."""
        passages = []
        wants_steps = re.search(r"步骤|流程|顺序|如何|怎么(?:做|办|操作)|\b(?:steps|how|procedure)\b", query, re.I)
        for chunk in chunks:
            content = chunk["content"]
            format_name = (chunk.get("metadata") or {}).get("format")
            is_pdf = format_name == "pdf" or any(str(part).startswith("PDF 第 ") for part in chunk.get("section_path", []))
            if is_pdf:
                spans = [content]
            elif format_name == "html":
                spans = []
                for block in content.split("\n\n"):
                    if wants_steps or "\u2003" in block:
                        spans.append(block)
                    else:
                        spans.extend(block.splitlines())
            else:
                # Older indexes have only single line breaks. Keep short
                # clauses together in case an instruction spans several lines.
                spans = [content] if len(content) <= 100 else content.splitlines()
            passages.extend(dict(chunk, content=span) for span in spans if span.strip())
        if not passages:
            return chunks[:3]

        if field := contact_lookup(query):
            passages = [p for p in passages if has_contact_value(p["content"], field)]
            if not passages:
                return []
        if self.strict_excerpts:
            passages = supporting_excerpts(query, passages)
            if not passages:
                return []

        subject = self.applicability.subject_text(query) if self.applicability else query.casefold()
        if "\n补充条件：" in query:
            supplement = query.partition("\n补充条件：")[2]
            subject += " " + (self.applicability.subject_text(supplement) if self.applicability else supplement)

        def terms(text):
            # Weak character matches still find inflections or a shortened symptom.
            return set(tokenize(text)) | set(re.findall(r"[\u4e00-\u9fff]", text))

        wants_identifier = bool(re.search(r"什么型号|哪个型号|型号是|编号是|what model", subject))
        # A field name describes the expected answer shape. A manual's generic
        # mention of “型号” is not evidence for the model of the requested part.
        topic = re.sub(r"型号|编号|\bmodel\b", " ", subject) if wants_identifier else subject
        query_terms = terms(topic) - set("的了是我那么吗该个要在可用有怎什")
        previous = query.partition("\n上一轮问题：")[2].partition("\n适用条件：")[0]
        if self.applicability:
            previous = self.applicability.subject_text(previous)
        previous_terms = {t for t in tokenize(previous) if len(t) > 1} - query_terms
        matches = [terms(p["content"]) & (query_terms | previous_terms) for p in passages]
        counts = Counter(term for matched in matches for term in matched)
        weights = {t: math.log1p(len(passages) / (1 + n)) * (0.4 if len(t) == 1 else 1)
                   for t, n in counts.items()}

        def score(passage, matched):
            line = passage["content"]
            total = sum(weights[t] for t in sorted(matched & query_terms))
            if wants_identifier and re.search(r"(?=[a-z0-9-]*[a-z])(?=[a-z0-9-]*\d)[a-z0-9-]+", line, re.I):
                total *= 2
            if "\u2003" in line:
                row_key = line.rsplit("\n", 1)[-1].partition("\u2003")[0]
                total += sum(weights[t] for t in sorted(terms(row_key) & matched))
            return total

        ranked = sorted(((score(p, m), p, m) for p, m in zip(passages, matches)), key=lambda item: -item[0])
        best, first, first_matches = ranked[0]
        comparison = re.search(r"分别|各自|\brespectively\b", subject)
        if comparison:
            # Additional excerpts must address an explicitly coordinated topic,
            # rather than a date or other background term elsewhere in the query.
            preceding = subject[:comparison.start()].rstrip(" ,，")
            clause = re.split(r"[，,。；;？?\n]", preceding)[-1]
            subjects = re.split(r"、|以及|和|与|\band\b", clause)
            remaining = {t for part in subjects for t in tokenize(part) if len(t) > 1} - first_matches
            selected = [first]
            for _, passage, matched in ranked[1:]:
                if len(subjects) < 2 or not remaining or len(selected) == 3:
                    break
                covered = matched & remaining
                if covered:
                    selected.append(passage)
                    remaining -= covered
            if len(selected) > 1:
                return selected
        if previous_terms:
            # Lead with the current request. Fill the other slots with short
            # passages that cover both it and the user's previously stated setup.
            contextual = []
            for p, matched in zip(passages, matches):
                shared = matched & previous_terms
                if p is first or not shared or not matched & query_terms:
                    continue
                frequencies = Counter(tokenize(p["content"]))
                support = sum(weights[t] * (1 + math.log(frequencies[t])) for t in sorted(shared) if frequencies[t])
                relevance = (score(p, matched) + support) / (1 + len(p["content"]) / 100)
                contextual.append((relevance, p))
            if contextual:
                contextual.sort(key=lambda item: -item[0])
                # A weaker match may share only the general task while
                # describing a different workflow from the user's.
                cutoff = contextual[0][0] * 0.9
                return [first, *(p for relevance, p in contextual[:2] if relevance >= cutoff)]
        # A specific identifier or table record answers a lookup. Competing
        # nearby paragraphs often describe a different part or condition.
        if re.search(r"哪里|哪儿|何处|\bwhere\b", subject):
            # A distinct task in the same guide can repeat only the subject.
            # Keep ties and independently matching alternatives.
            first_topic = first_matches & query_terms
            ranked = [entry for entry in ranked if entry[1].get("doc_id") != first.get("doc_id")
                      or not (entry[2] & query_terms) < first_topic]
        threshold = 0.95 if wants_identifier or "\u2003" in first["content"] else 0.72
        return [p for value, p, _ in ranked[:3] if value >= best * threshold]
