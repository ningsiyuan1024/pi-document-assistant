"""策略沙箱：对相同历史问题重跑基线与候选 Skill，并记录对照结果。"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.harness.base import Intent
from app.loop.skill_executor import SkillPlan


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class StrategyEvaluator:
    def __init__(self, retrieval_agent, answer_agent, verifier_agent, rule_engine, skill_executor) -> None:
        self.retrieval = retrieval_agent
        self.answer = answer_agent
        self.verifier = verifier_agent
        self.rules = rule_engine
        self.executor = skill_executor

    async def replay_skill(self, skill: dict[str, Any], traces: list[dict[str, Any]], limit: int = 20,
                           *, predecessor: dict[str, Any] | None = None) -> dict[str, Any]:
        patterns = skill.get("trigger", {}).get("intent_patterns", [])
        dept = skill.get("dept_id")
        cases = [
            t for t in traces
            if (t.get("verification") or {}).get("status") != "clarification"
            and t.get("local_skill_path", True)
            and (t.get("applicability") or {}).get("selection") != "policy"
            and (not dept or set(t.get("department_scope") or (t.get("intent") or {}).get("depts") or []) == {dept})
            and any(p and p in t.get("query", "") for p in patterns)
        ][:limit]
        baseline_scores: list[float] = []
        candidate_scores: list[float] = []
        details: list[dict[str, Any]] = []
        for trace in cases:
            query = trace.get("query", "")
            # An empty answer has no cited departments. Replay the search scope that produced it.
            depts = trace.get("department_scope", (trace.get("intent") or {}).get("depts")) or None
            doc_ids = trace.get("retrieval_document_ids", (trace.get("applicability") or {}).get("doc_ids"))
            document_scope = set(doc_ids) if doc_ids is not None else None
            rules = await self.rules.active_rules(depts)
            intent = Intent(type=(trace.get("intent") or {}).get("type", "other"), depts=depts or [])

            rewrites = trace.get("rewritten_queries") or [query]
            baseline_plan = SkillPlan(queries=list(rewrites), top_k=self.executor.default_top_k)
            if predecessor and any(p and p in query for p in predecessor.get("trigger", {}).get("intent_patterns", [])):
                self.executor.apply_workflow(baseline_plan, predecessor, query)
            base_chunks = await self.retrieval.retrieve(list(dict.fromkeys(baseline_plan.queries)), depts,
                                                        top_k=baseline_plan.top_k, doc_ids=document_scope)
            base_answer = await self.verifier.generate_verified(
                self.answer, query, base_chunks, rules=rules, intent=intent,
                instructions="；".join(baseline_plan.instructions),
            )

            plan = SkillPlan(queries=list(rewrites), top_k=self.executor.default_top_k)
            self.executor.apply_workflow(plan, skill, query)
            candidate_chunks = await self.retrieval.retrieve(
                list(dict.fromkeys(plan.queries)), depts, top_k=plan.top_k, doc_ids=document_scope,
            )
            candidate_answer = await self.verifier.generate_verified(
                self.answer, query, candidate_chunks, rules=rules, intent=intent,
                instructions="；".join(plan.instructions),
            )
            base_verdict, candidate_verdict = base_answer.verification, candidate_answer.verification
            base_score = float(base_verdict["passed"])
            candidate_score = float(candidate_verdict["passed"])
            baseline_scores.append(base_score)
            candidate_scores.append(candidate_score)
            details.append({
                "trace_id": trace.get("_id"), "query": query,
                "baseline_score": base_score, "candidate_score": candidate_score,
                "baseline_passed": base_verdict["passed"], "candidate_passed": candidate_verdict["passed"],
                "baseline_verification": base_verdict, "candidate_verification": candidate_verdict,
                "baseline_answer": base_answer.content, "candidate_answer": candidate_answer.content,
                "baseline_retrieved": len(base_chunks), "candidate_retrieved": len(candidate_chunks),
                "baseline_queries": baseline_plan.queries, "candidate_queries": plan.queries,
                "baseline_top_k": baseline_plan.top_k, "candidate_top_k": plan.top_k,
            })
        n = len(cases)
        baseline = sum(baseline_scores) / n if n else 0.0
        candidate = sum(candidate_scores) / n if n else 0.0
        return {
            "sample_count": n, "predecessor_id": (predecessor or {}).get("_id"), "baseline_score": round(baseline, 4),
            "candidate_score": round(candidate, 4), "delta": round(candidate - baseline, 4),
            "passed": candidate > 0 and candidate >= baseline, "details": details, "created_at": _now(),
        }
