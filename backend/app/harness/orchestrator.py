"""Orchestrator：总调度，编排多智能体 DAG 完成一次问答。

流程：Skills/Hooks/Rules 加载 → FAQ 缓存 → Intent → Hook 扩展 → Rewrite → Retrieve
      → Answer → Verify（最多 2 次打回）→ 返回答案 + 引用 + trace。
"""
from __future__ import annotations

import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from app.policy_scope import PolicyDecision, PolicyMap
from app.retrieval.applicability import ApplicabilityMap
from app.config import Settings
from app.harness.agents.answer_agent import AnswerAgent
from app.harness.agents.dept_router import DeptRouter
from app.harness.agents.feedback_agent import FeedbackAgent
from app.harness.agents.intent_agent import IntentAgent
from app.harness.agents.query_rewriter import QueryRewriter
from app.harness.agents.retrieval_agent import RetrievalAgent
from app.harness.agents.verifier_agent import VerifierAgent
from app.harness.base import Answer, Citation, VerificationResult
from app.integrations.pi_client import PiAgentClient
from app.integrations.dept_agent_client import DepartmentAgentClient
from app.loop.hook_engine import HookEngine
from app.loop.loop_engine import LoopEngine
from app.loop.rule_engine import RuleEngine
from app.loop.skill_executor import SkillExecutor
from app.memory.department import DepartmentMemory
from app.memory.user import UserMemory
from app.memory.working import WorkingMemory
from app.memory.episodic import EpisodicMemory
from app.memory.organization import OrganizationMemory
from app.memory.context_builder import MemoryContext, MemoryContextBuilder
from app.storage.store import DataStore
from app.utils.logging import get_logger
from app.utils import metrics

logger = get_logger(__name__)

class Orchestrator:
    def __init__(
        self,
        settings: Settings,
        store: DataStore,
        working_memory: WorkingMemory,
        user_memory: UserMemory,
        dept_memory: DepartmentMemory,
        episodic_memory: EpisodicMemory,
        memory_context_builder: MemoryContextBuilder,
        organization_memory: OrganizationMemory,
        intent_agent: IntentAgent,
        dept_router: DeptRouter,
        query_rewriter: QueryRewriter,
        retrieval_agent: RetrievalAgent,
        answer_agent: AnswerAgent,
        verifier_agent: VerifierAgent,
        feedback_agent: FeedbackAgent,
        loop_engine: LoopEngine,
        hook_engine: HookEngine,
        rule_engine: RuleEngine,
        skill_executor: SkillExecutor,
        dept_agent_client: Optional[DepartmentAgentClient] = None,
        pi_client: Optional[PiAgentClient] = None,
        applicability: ApplicabilityMap | None = None,
    ) -> None:
        self.applicability = applicability or ApplicabilityMap.from_path(settings.document_applicability_path)
        self.policy = PolicyMap.from_path(settings.document_policy_path)
        self.settings = settings
        self.store = store
        self.working_memory = working_memory
        self.user_memory = user_memory
        self.dept_memory = dept_memory
        self.episodic_memory = episodic_memory
        self.memory_context_builder = memory_context_builder
        self.organization_memory = organization_memory
        self.intent_agent = intent_agent
        self.dept_router = dept_router
        self.query_rewriter = query_rewriter
        self.retrieval_agent = retrieval_agent
        self.answer_agent = answer_agent
        self.verifier_agent = verifier_agent
        self.feedback_agent = feedback_agent
        self.loop_engine = loop_engine
        self.hook_engine = hook_engine
        self.rule_engine = rule_engine
        self.skill_executor = skill_executor
        self.dept_agent_client = dept_agent_client
        self.pi_client = pi_client

    async def answer(
        self,
        query: str,
        session_id: str = "",
        user_id: str = "anonymous",
        dept_ids: Optional[list[str]] = None,
        external_memory_context: str = "",
        *,
        authenticated_role: str = "",
    ) -> dict[str, Any]:
        session_id = session_id or uuid.uuid4().hex
        started = time.perf_counter()

        user_message = query
        input_query = self.applicability.corrected_input(query)
        query = input_query
        context = await self.working_memory.get_context(session_id)
        if self.policy:
            policy_depts = dept_ids
            if self.settings.dept_id:
                if policy_depts and any(dept != self.settings.dept_id for dept in policy_depts):
                    raise PermissionError("部门 Agent 禁止处理其它部门请求")
                policy_depts = [self.settings.dept_id]
            scope = None if not policy_depts or "dept_all" in policy_depts else policy_depts
            previous_policy = context.get("policy_subject")
            decision = self.policy.decide(user_message, user_id, scope, previous_policy)
            if decision is not None:
                return await self._answer_policy(decision, user_message, session_id, user_id, scope, started)
            if previous_policy and previous_policy["user_id"] == user_id:
                await self.working_memory.set_policy_subject(session_id, None)

        pending = context.get("pending_question")
        reply_kind = None
        selection = "correction" if input_query != user_message else "user"
        subject = context.get("document_subject")
        if "document_subject" not in context and context["messages"]:
            # Read sessions created before subjects were stored independently of answers.
            last = context["messages"][-1]
            subject = last.get("document_context") if last.get("role") == "assistant" else None
        if pending and pending.get("user_id") == user_id:
            # The stored None represents the explicit dept_all route.
            pending_depts = pending["departments"] if pending["departments"] is not None else ["dept_all"]
            if not dept_ids or set(dept_ids) == set(pending_depts):
                reply_kind = self.applicability.selector_reply(query)
            if reply_kind:
                selection = "clarification_reply"
                query = pending["query"] + "\n补充条件：" + input_query
                dept_ids = dept_ids or pending_depts

        elif subject and subject.get("user_id") == user_id:
            previous_depts = subject["departments"] or ["dept_all"]
            if not dept_ids or set(dept_ids) == set(previous_depts):
                if self.applicability.refers_to_previous(input_query):
                    selection = "session"
                    query = (user_message + "\n上一轮问题：" + subject["question"]
                             + "\n适用条件：" + " ".join(subject["selectors"]))
                    dept_ids = dept_ids or previous_depts
                elif self.applicability.selector_reply(input_query):
                    selection = "correction"
                    reply_kind = self.applicability.selector_reply(input_query)
                    topic = self.applicability.subject_text(subject["question"])
                    replacement = input_query
                    if reply_kind == "known" and not self.applicability.matched_terms(input_query)["models"]:
                        old_terms = self.applicability.matched_terms(" ".join(subject["selectors"]))
                        replacement = " ".join([*old_terms["models"], input_query])
                    query = topic + "\n补充条件：" + replacement
                    dept_ids = dept_ids or previous_depts

        # 0. 自动部门路由（用户未指定部门时，由 DeptRouter 匹配最符合的部门）
        route: Optional[dict[str, Any]] = None
        effective_dept_ids = dept_ids
        if self.settings.dept_id:
            if effective_dept_ids and any(d != self.settings.dept_id for d in effective_dept_ids):
                raise PermissionError("部门 Agent 禁止处理其它部门请求")
            effective_dept_ids = [self.settings.dept_id]
        access_depts = None if not effective_dept_ids or "dept_all" in effective_dept_ids else effective_dept_ids
        if reply_kind == "unknown":
            allowed_ids, binding_rows = [], []
        else:
            allowed_ids, binding_rows = await self.applicability.resolve_with_evidence(query, access_depts, self.store)
        doc_ids = None if allowed_ids is None else set(allowed_ids)
        if not effective_dept_ids:
            mapped_depts = sorted({row["department"] for row in binding_rows})
            route = await self.dept_router.route(query, document_departments=mapped_depts)
            effective_dept_ids = route.get("dept_ids") or None

        # 会话/情景记忆：append-only 记录用户输入，并构建第一阶段上下文。
        previous = await self.working_memory.history(session_id)
        if not pending and previous and previous[-1].get("role") == "assistant":
            # 同会话继续提问是一种弱负反馈，后续 Loop 会结合显式反馈共同判断。
            await self.loop_engine.feedback_collector.collect_implicit(
                session_id, user_id, query, previous[-1].get("content", ""), "follow_up",
                {"previous_answer": previous[-1].get("content", "")},
            )
        await self.working_memory.append_message(session_id, "user", user_message)
        await self.episodic_memory.append_event(session_id, user_id, "user_message", user_message)
        # Hooks, rules and skills are loaded by their executors when used.
        initial_memory = await self.memory_context_builder.build(
            session_id, user_id, query, effective_dept_ids, include_organization=False, include_procedures=False
        )

        # 1. 加载动态 Hooks；Rules 在部门范围确定后加载。
        hooks = await self.hook_engine.active_hooks()

        # 3. Intent
        initial_prompt = self.memory_context_builder.render(initial_memory, external_memory_context)
        intent = await self.intent_agent.infer(query, user_id, initial_prompt)
        intent.raw["query"] = query
        await self.working_memory.set_intent(session_id, intent.raw)

        # 4. Hook 扩展（跨部门协同）
        resolved_depts = list(effective_dept_ids or intent.depts)
        matched_hooks = self.hook_engine.evaluate(hooks, query, intent)
        resolved_depts = await self.hook_engine.apply(matched_hooks, intent, resolved_depts)
        if dept_ids or self.settings.dept_id or binding_rows:
            resolved_depts = list(effective_dept_ids)
        scope_depts = None if "dept_all" in resolved_depts else resolved_depts
        clarification = None
        if doc_ids is None or len(doc_ids) > 1:
            clarification = await self.applicability.clarification(
                query, scope_depts, self.store, evidence=binding_rows if doc_ids is not None else None,
            )
        if doc_ids is not None or clarification:
            route = dict(route or {})
            route["applicability"] = {
                "selection": selection, "terms": self.applicability.matched_terms(query), "documents": binding_rows,
                "doc_ids": allowed_ids, "question": clarification,
            }
        # User-provided selectors come from the request and active bindings. Model
        # output, citations and verdicts are deliberately absent from this state.
        next_subject = None
        if binding_rows and not clarification:
            terms = route["applicability"]["terms"]
            if len(terms["models"]) <= 1 and len(terms["versions"]) <= 1:
                next_subject = {
                    "user_id": user_id, "departments": scope_depts,
                    "selectors": [*terms["models"], *terms["versions"]],
                    "question": query.partition("\n上一轮问题：")[0][:800],
                }
        await self.working_memory.set_document_subject(session_id, next_subject)
        if selection == "correction" and reply_kind == "unknown":
            await self.working_memory.set_pending_question(session_id, {
                "query": topic, "user_id": user_id, "departments": scope_depts,
            })
        if clarification or doc_ids == set():
            if clarification:
                await self.working_memory.set_pending_question(session_id, {
                    "query": query, "user_id": user_id, "departments": scope_depts,
                })
            no_match = "当前可用文档中没有与所给条件匹配的资料。"
            if reply_kind:
                no_match += "请核对后补充型号或软件版本，我会继续回答刚才的问题。"
            response = Answer(
                content=clarification or no_match,
                confidence=0.0, dept_ids=resolved_depts,
                verification={"status": "clarification" if clarification else "unverified",
                              "passed": False, "has_evidence": False, "score": 0.0},
            )
            trace_id = await self._finalize(session_id, user_id, query, response, intent.type, [], started, route, scope_depts, user_message=user_message)
            if pending and not clarification and not reply_kind:
                await self.working_memory.set_pending_question(session_id, None)
            return self._to_response(session_id, response, [], intent.type, route=route, trace_id=trace_id)
        if self.policy:
            ordinary_ids = await self.policy.ordinary_document_ids(self.store, scope_depts or None)
            if ordinary_ids is not None:
                doc_ids = ordinary_ids if doc_ids is None else doc_ids & ordinary_ids
        rules = await self.rule_engine.active_rules(resolved_depts)

        if doc_ids is None and self.dept_agent_client is not None and self.dept_agent_client.enabled and resolved_depts:
            # Each department recalls authorized organization memory from its own scope.
            sub_answers, failed = await self.dept_agent_client.answer_many(
                query, resolved_depts, session_id, user_id, initial_prompt
            )
            if sub_answers:
                degraded: list[str] = []
                if failed:
                    fallback_chunks = await self.retrieval_agent.retrieve([query], failed, top_k=self.settings.hybrid_topk)
                    degraded = sorted({c["dept_id"] for c in fallback_chunks if c.get("dept_id") in failed})
                    if degraded:
                        fallback_rules = await self.rule_engine.active_rules(degraded)
                        fallback = await self.verifier_agent.generate_verified(
                            self.answer_agent, query, fallback_chunks, rules=fallback_rules, intent=intent,
                        )
                        fallback = await self._enrich_citations(fallback)
                        sub_answers.append({
                            "answer": fallback.content, "citations": [c.to_dict() for c in fallback.citations],
                            "dept_ids": degraded, "confidence": fallback.confidence, "verification": fallback.verification,
                        })
                        failed = [dept for dept in failed if dept not in degraded]
                merged, evidence = await self._merge_department_answers(query, sub_answers, failed, degraded, resolved_depts)
                trace_id = await self._finalize(session_id, user_id, query, merged, intent.type, evidence, started, route, scope_depts, user_message=user_message)
                await self.memory_context_builder.record_usage(initial_memory, session_id, trace_id, user_id)
                if pending:
                    await self.working_memory.set_pending_question(session_id, None)
                return self._to_response(session_id, merged, evidence, intent.type, route=route, trace_id=trace_id)

        memory_context = initial_memory
        include_org = bool(authenticated_role) and doc_ids is None
        if include_org or intent.raw.get("entities"):
            memory_context = await self.memory_context_builder.build(
                session_id, user_id, query, resolved_depts, role=authenticated_role,
                include_organization=include_org, include_procedures=False,
            )
        memory_prompt = self.memory_context_builder.render(memory_context, external_memory_context)

        # 5. Query Rewrite
        queries = await self.query_rewriter.rewrite(query, intent, memory_prompt)
        matched_skills = await self.skill_executor.matching(query, resolved_depts)
        skill_plan = await self.skill_executor.prepare(
            query, queries, matched_skills, session_id=session_id, user_id=user_id
        )

        # 6. Retrieval
        chunks = await self.retrieval_agent.retrieve(
            skill_plan.queries, resolved_depts, top_k=skill_plan.top_k, doc_ids=doc_ids,
        )
        # 组织记忆只能引导回查官方事实，其 source chunk 与普通检索证据统一去重。
        retrieved_chunks = list(chunks)
        chunks = []
        seen_chunks: set[str] = set()
        for source_chunk in memory_context.evidence_chunks:
            if doc_ids is not None and source_chunk.get("doc_id") not in doc_ids:
                continue
            chunk_id = source_chunk.get("_id") or source_chunk.get("id")
            if chunk_id and chunk_id not in seen_chunks:
                chunks.append(source_chunk)
                seen_chunks.add(chunk_id)
        for retrieved in retrieved_chunks:
            chunk_id = retrieved.get("_id") or retrieved.get("id")
            if chunk_id and chunk_id not in seen_chunks:
                chunks.append(retrieved)
                seen_chunks.add(chunk_id)
        chunks = chunks[: skill_plan.top_k]
        await self.working_memory.set_retrieved(session_id, chunks)

        # 7. Answer（注入 Skill workflow 的实际执行结果）
        answer = await self.verifier_agent.generate_verified(
            self.answer_agent, query, chunks, rules=rules, intent=intent,
            instructions="；".join(skill_plan.instructions), memory_context=memory_prompt,
        )
        answer = await self._enrich_citations(answer)
        passed = answer.verification["passed"]

        # 8.5 更新命中 Skill 的指标（触发次数 + 成功率）
        if skill_plan.treatment_skills:
            await self._record_skill_usage(skill_plan.treatment_skills, passed)

        # 9. 收尾：工作记忆 / trace / 自动反馈 / 用户&部门记忆
        trace_id = await self._finalize(
            session_id, user_id, query, answer, intent.type, chunks, started, route, scope_depts,
            user_message=user_message, replay_context={"rewritten_queries": list(queries),
                                                       "memory_budget": self.memory_context_builder.budget_record(memory_prompt),
                                                       "retrieval_document_ids": sorted(doc_ids) if doc_ids is not None else None},
        )
        await self.skill_executor.record_outcome(
            skill_plan.execution_ids, passed, trace_id
        )
        await self.memory_context_builder.record_usage(memory_context, session_id, trace_id, user_id)
        if pending:
            await self.working_memory.set_pending_question(session_id, None)
        return self._to_response(session_id, answer, chunks, intent.type, route=route, trace_id=trace_id)

    async def _answer_policy(
        self, decision: PolicyDecision, query: str, session_id: str, user_id: str,
        scope: list[str] | None, started: float,
    ) -> dict[str, Any]:
        assert self.policy is not None
        evidence = await self.policy.evidence(decision, self.store)
        chunks = [chunk for chunk, _ in evidence]
        if evidence:
            citations = [
                Citation(doc_id=chunk["doc_id"], doc_title=chunk["doc_title"], dept_id=chunk["dept_id"],
                         chunk_index=chunk["chunk_index"], section_path=chunk.get("section_path", []), snippet=snippet)
                for chunk, snippet in evidence
            ]
            answer = Answer(
                content="制度原文：\n" + "\n\n".join(f"[来源{i}] {c.snippet}" for i, c in enumerate(citations, 1)),
                citations=citations, dept_ids=sorted({c.dept_id for c in citations}),
                confidence=0.7, origin="excerpt",
            )
            verdict = await self.verifier_agent.verify(query, answer, chunks)
            if verdict.status == "extractive":
                answer.verification = verdict.to_dict()
                answer = await self._enrich_citations(answer)
        if not evidence or not answer.verification:
            answer = Answer(
                content=decision.clarification or "现有文档未提供与所给条件及问题匹配的制度依据。",
                confidence=0.0, dept_ids=scope or [],
                verification={"status": "clarification" if decision.clarification else "unverified",
                              "passed": False, "has_evidence": False, "score": 0.0},
            )
            chunks = []

        await self.working_memory.append_message(session_id, "user", query)
        await self.episodic_memory.append_event(session_id, user_id, "user_message", query)
        await self.working_memory.set_pending_question(session_id, None)
        await self.working_memory.set_document_subject(session_id, None)
        await self.working_memory.set_policy_subject(session_id, decision.subject)
        await self.working_memory.set_retrieved(session_id, chunks)
        route = {"dept_ids": answer.dept_ids, "applicability": {
            "selection": "policy", "doc_ids": sorted({c.doc_id for c in answer.citations}),
            "question": decision.clarification,
        }}
        trace_id = await self._finalize(session_id, user_id, query, answer, "policy", chunks, started, route, scope,
                                        user_message=query)
        return self._to_response(session_id, answer, chunks, "policy", route=route, trace_id=trace_id)

    async def _merge_department_answers(
        self, query: str, results: list[dict[str, Any]], failed: list[str], degraded: list[str],
        allowed_depts: list[str],
    ) -> tuple[Answer, list[dict[str, Any]]]:
        sections: list[str] = []
        citations: list[Citation] = []
        dept_ids: list[str] = []
        scores: list[float] = []
        invalid_references = False
        evidence = []
        for item in results:
            current = list(item.get("dept_ids") or ([item["request_department"]] if item.get("request_department") else []))
            if set(current) - set(allowed_depts):
                invalid_references = True
                continue
            dept_ids.extend(current)
            label = "、".join(current) or "相关部门"
            local_citations = item.get("citations") or []
            original = item.get("answer", "")
            status = (item.get("verification") or {}).get("status")
            references = set(re.findall(r"\[来源[0-9]+\]", original))
            valid_refs = {f"[来源{i}]" for i in range(1, len(local_citations) + 1)}
            if references - valid_refs or (status in ("passed", "extractive") and not references):
                invalid_references = True
                continue
            ref_map = {}
            excerpts = []
            for index, c in enumerate(local_citations, 1):
                source_dept = c.get("dept_id")
                chunk_id = f"{c.get('doc_id')}:{c.get('chunk_index', 0)}"
                canonical = (await self.store.active_evidence_by_id([chunk_id], source_dept, None)
                             if source_dept and source_dept in current else {})
                chunk = canonical.get(chunk_id)
                if not chunk or not c.get("snippet", "").strip() or c["snippet"] not in chunk.get("content", ""):
                    invalid_references = True
                    break
                local_ref = f"[来源{index}]"
                if status == "extractive" and local_ref not in references:
                    continue
                ref_map[local_ref] = f"[来源{len(citations) + 1}]"
                citations.append(Citation(
                    doc_id=chunk["doc_id"], doc_title=chunk.get("doc_title", ""),
                    dept_id=chunk["dept_id"], chunk_index=chunk["chunk_index"],
                    section_path=chunk.get("section_path", []), snippet=c["snippet"],
                ))
                evidence.append(chunk)
                if status == "extractive":
                    excerpts.append(f"{ref_map[local_ref]} {c['snippet']}")
            else:
                if status == "extractive":
                    content = "\n\n".join(excerpts)
                else:
                    content = re.sub(r"\[来源[0-9]+\]", lambda m: ref_map[m[0]], original)
                sections.append(f"【{label}】\n{content}")
                scores.append(float(item.get("confidence", 0.0)))
        if failed:
            sections.append("以下部门暂时不可用，已返回其余部门结果：" + "、".join(failed))
        if degraded:
            sections.append("以下部门服务超时，已使用共享检索降级回答：" + "、".join(degraded))
        merged = Answer(
            content="\n\n".join(sections), citations=citations,
            dept_ids=sorted(set(dept_ids)), confidence=sum(scores) / len(scores) if scores else 0.0,
        )
        statuses = [(item.get("verification") or {}).get("status") for item in results]
        if invalid_references:
            verdict = VerificationResult("failed", issues=["部门回答引用编号无效"], has_evidence=bool(evidence))
        elif "failed" in statuses:
            verdict = VerificationResult("failed", issues=["部门回答未通过校验"], has_evidence=bool(evidence))
        elif failed:
            verdict = VerificationResult(issues=["部分部门未能返回可核对的结果"], has_evidence=bool(evidence))
        elif not statuses or not all(s in ("passed", "extractive") for s in statuses):
            verdict = VerificationResult(issues=["部门回答缺少事实校验结果"], has_evidence=bool(evidence))
        else:
            if all(s == "extractive" for s in statuses):
                merged.origin = "excerpt"
            verdict = await self.verifier_agent.verify(query, merged, evidence)
        merged.apply_verdict(verdict)
        merged = await self._enrich_citations(merged)
        merged.verification = {
            **merged.verification, "partial": bool(failed),
            "failed_departments": failed, "degraded_departments": degraded,
        }
        return merged, evidence

    # ---------- 内部 ----------
    async def _match_active_skills(self, query: str) -> list[dict[str, Any]]:
        """按意图关键词匹配已生效的 Skill。"""
        skills = await self.store.list_skills(status="active")
        return [s for s in skills if any(p in query for p in s.get("trigger", {}).get("intent_patterns", []))]

    @staticmethod
    def _skill_hint_text(matched: list[dict[str, Any]]) -> str:
        if not matched:
            return ""
        return "额外要求：" + "；".join(
            f"命中技能[{s.get('name', '')}]，按 {s.get('action', {}).get('type', 'workflow')} 处理" for s in matched
        )

    async def _record_skill_usage(self, matched_skills: list[dict[str, Any]], passed: bool) -> None:
        """更新命中 Skill 的指标：触发次数 + 成功次数 + 成功率 + 最近触发时间。"""
        now = datetime.now(timezone.utc).isoformat()
        for s in matched_skills:
            metrics.SKILL_TRIGGER.labels(skill=s.get("name", s.get("_id", ""))).inc()
            await self.store.record_skill_outcome(s["_id"], passed, now)

    @staticmethod
    def _answer_from_pi(pi_result: dict[str, Any]) -> Answer:
        """把 pi 服务返回结果转换为 Answer。"""
        citations = [
            Citation(
                doc_id=c.get("doc_id", ""),
                doc_title=c.get("doc_title", ""),
                dept_id=c.get("dept_id", ""),
                chunk_index=c.get("chunk_index", 0),
                section_path=c.get("section_path", []),
                snippet=c.get("snippet", ""),
            )
            for c in pi_result.get("citations", [])
        ]
        return Answer(
            content=pi_result.get("answer", ""),
            citations=citations,
            dept_ids=pi_result.get("deptIds", []),
            confidence=float(pi_result.get("confidence", 0.8)),
            verification=pi_result.get("verification", {}),
        )

    async def _enrich_citations(self, answer: Answer) -> Answer:
        """Attach the indexed document's source to each citation."""
        documents = {}
        for c in answer.citations:
            if c.doc_id and c.doc_id not in documents:
                documents[c.doc_id] = await self.store.get_document(c.doc_id)
            if doc := documents.get(c.doc_id):
                c.attach_document(doc)
        return answer

    async def _finalize(
        self,
        session_id: str,
        user_id: str,
        query: str,
        answer: Answer,
        intent_type: str,
        chunks: list[dict[str, Any]],
        started: float,
        route: Optional[dict[str, Any]],
        department_scope: list[str] | None,
        *, user_message: str, replay_context: dict[str, Any] | None = None,
    ) -> str:
        latency_ms = int((time.perf_counter() - started) * 1000)
        await self.working_memory.append_message(session_id, "assistant", answer.content)

        # 自动反馈（Verifier 结果）
        status = answer.verification.get("status", "unverified")
        signal = {"passed": "verifier_pass", "failed": "verifier_fail"}.get(status, "verifier_" + status)
        await self.feedback_agent.collect(
            session_id=session_id,
            user_id=user_id,
            query=query,
            answer=answer,
            signal=signal,
            kind="auto",
            intent_type=intent_type,
            detail={"verification": answer.verification},
        )

        # Trace（供 Loop 回放）
        trace = {
                "session_id": session_id,
                "user_id": user_id,
                "query": query,
                "user_query": user_message,
                "intent": {"type": intent_type, "depts": answer.dept_ids},
                "applicability": (route or {}).get("applicability"),
                "department_scope": department_scope,
                "retrieved_chunks": chunks[:10],
                "answer": answer.content,
                "citations": [c.to_dict() for c in answer.citations],
                "verification": answer.verification,
                "local_skill_path": replay_context is not None,
                **(replay_context or {}),
                "latency_ms": latency_ms,
                "cost": 0.0,
                "success": status == "passed",
            }
        await self.loop_engine.record_trace(trace)
        await self.episodic_memory.append_event(
            session_id, user_id, "assistant_message", answer.content, dept_ids=answer.dept_ids,
            trace_id=trace["_id"], metadata={"citations": [c.to_dict() for c in answer.citations], "verification": answer.verification},
        )
        # 确定性滚动摘要，避免额外 LLM 调用；后续可由异步摘要器提升质量。
        context = await self.working_memory.get_context(session_id)
        recent = context.get("messages", [])[-4:]
        summary = " | ".join(f"{m.get('role')}:{m.get('content', '')[:240]}" for m in recent)
        await self.working_memory.set_summary(session_id, summary)
        await self.episodic_memory.update_summary(
            session_id, user_id, summary, entities=context.get("entities") or {},
            citation_ids=[c.to_dict().get("doc_id", "") + ":" + str(c.to_dict().get("chunk_index", 0)) for c in answer.citations],
        )

        # 用户记忆 / 部门热点
        await self.user_memory.record_query(user_id, query, intent_type)
        for dept_id in answer.dept_ids:
            await self.dept_memory.bump_hot_query(dept_id, query)

        metrics.QUERY_TOTAL.labels(dept=",".join(answer.dept_ids) or "all", intent=intent_type).inc()
        metrics.QUERY_LATENCY.labels(dept=",".join(answer.dept_ids) or "all").observe(latency_ms / 1000.0)
        return trace["_id"]

    @staticmethod
    def _to_response(
        session_id: str,
        answer: Answer,
        chunks: list[dict[str, Any]],
        intent_type: str,
        route: Optional[dict[str, Any]] = None,
        *, trace_id: str,
    ) -> dict[str, Any]:
        return {
            "session_id": session_id, "trace_id": trace_id,
            "answer": answer.content,
            "citations": [c.to_dict() for c in answer.citations],
            "dept_ids": answer.dept_ids,
            "confidence": answer.confidence,
            "intent_type": intent_type,
            "verification": answer.verification,
            "retrieved_count": len(chunks),
            "route": route,
        }
