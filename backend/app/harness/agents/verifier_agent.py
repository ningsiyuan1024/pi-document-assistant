"""Verifier Agent：答案校验（引用支撑 / 与原文矛盾 / 遗漏 / 格式），不通过打回重写。"""
from __future__ import annotations

from typing import Any

from app.harness.agents.answer_agent import AnswerAgent
from app.harness.base import Answer, Intent, SOURCE_REFERENCE, VerificationResult
from app.llm.client import ChatMessage, LLMClient
from app.utils.logging import get_logger
from app.integrations.pi_runtime import PiAgentRuntimeClient

logger = get_logger(__name__)
MAX_VERIFY_RETRY = 2

VERIFY_PROMPT = """你是答案校验助手。检查答案是否可靠，仅输出 JSON：
{{"passed": true/false, "score": 0.0-1.0, "issues": ["问题1", "问题2"]}}

检查项：
1. 逐项对照结论旁的来源编号，确认该编号对应的原文支持这项结论。
2. 是否与原文矛盾
3. 是否遗漏关键信息
4. 引用格式是否正确

参考条款：
{chunks}

答案：
{answer}

用户问题：{query}
"""


class VerifierAgent:
    def __init__(
        self, llm: LLMClient, pi_runtime: PiAgentRuntimeClient | None = None, timeout: float = 3.0,
    ) -> None:
        self.llm = llm
        self.pi_runtime = pi_runtime
        self.timeout = timeout

    async def generate_verified(
        self, generator: AnswerAgent, query: str, chunks: list[dict[str, Any]], *,
        rules: list[dict[str, Any]], intent: Intent, instructions: str = "", memory_context: str = "",
    ) -> Answer:
        hints = instructions
        retries_left = MAX_VERIFY_RETRY
        while True:
            answer = await generator.generate(
                query, chunks, rules=rules, intent=intent, extra_instructions=hints, memory_context=memory_context,
            )
            verdict = await self.verify(query, answer, chunks)
            if verdict.status != "failed" or not retries_left:
                answer.apply_verdict(verdict)
                return answer
            hints = instructions + "\n上次回答存在以下问题，请修正：" + "；".join(verdict.issues)
            retries_left -= 1

    async def verify(self, query: str, answer: Answer, chunks: list[dict[str, Any]]) -> VerificationResult:
        if answer.origin == "no_evidence" or not any(c.get("content", "").strip() for c in chunks):
            return VerificationResult(issues=["没有可用于核对的原文"])
        if not answer.content.strip():
            return VerificationResult("failed", issues=["答案为空"])
        references = SOURCE_REFERENCE.findall(answer.content)
        valid_refs = {str(i + 1) for i in range(len(answer.citations))}
        if not references or not valid_refs.issuperset(references):
            return VerificationResult("failed", issues=["答案缺少有效的正文引用编号"])
        sources = {(c.get("doc_id"), c.get("chunk_index", 0)): c.get("content", "") for c in chunks}
        evidence = []
        for i, citation in enumerate(answer.citations, 1):
            content = sources.get((citation.doc_id, citation.chunk_index), "")
            if not citation.doc_id or not citation.snippet.strip() or citation.snippet not in content:
                return VerificationResult("failed", issues=[f"来源{i}无法定位到检索原文"])
            evidence.append(f"[来源{i}] {content}")
        if answer.extractive:
            return VerificationResult("extractive", issues=["原文摘录，未进行模型事实校验"], has_evidence=True)
        chunks_text = "\n\n".join(evidence)
        try:
            prompt = VERIFY_PROMPT.format(chunks=chunks_text, answer=answer.content, query=query)
            data = None
            if self.pi_runtime is not None:
                data = await self.pi_runtime.run_json(
                    "verify", "你是严谨的答案校验助手。", prompt,
                    timeout_seconds=self.timeout,
                )
            if not isinstance(data, dict):
                messages = [ChatMessage.system("你是严谨的答案校验助手。"), ChatMessage.user(prompt)]
                data = await self.llm.complete_json(messages, temperature=0.0)
            return VerificationResult.from_dict(data)
        except Exception as exc:  # noqa: BLE001
            logger.warning("答案校验模型不可用: %s", exc)
            return VerificationResult(issues=["校验模型不可用"], has_evidence=True)
