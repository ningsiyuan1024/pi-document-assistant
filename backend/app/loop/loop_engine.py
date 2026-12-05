"""Loop Engine：Execute → Observe → Reflect → Adapt → Deploy 五阶段循环。"""
from __future__ import annotations

import uuid
import copy
import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from app.config import Settings
from app.llm.client import ChatMessage, LLMClient
from app.llm.embeddings import EmbeddingClient
from app.loop.feedback_collector import FeedbackCollector
from app.loop.hook_engine import HookEngine
from app.loop.rule_engine import RuleEngine
from app.loop.skill_miner import SkillMiner
from app.loop.strategy_evaluator import StrategyEvaluator
from app.storage.store import DataStore
from app.utils.logging import get_logger
from app.integrations.pi_runtime import PiAgentRuntimeClient

logger = get_logger(__name__)

BAD_SIGNALS = {"down", "correction", "verifier_fail", "follow_up"}

REFLECT_PROMPT = """你是 Loop 反思助手。分析以下 bad case，判断根因并给出可执行的改进建议。

bad case：
{cases}

仅输出 JSON：
{{
  "root_causes": {{"retrieval": 0, "intent": 0, "generation": 0, "knowledge_gap": 0}},
  "suggestions": [
    {{"type": "rule|hook|skill", "title": "...", "detail": "..."}}
  ]
}}

根因分类：
- retrieval：chunk 没切好 / embedding 不准 / 关键词没扩展
- intent：部门路由错 / 问题类型判断错
- generation：幻觉 / 没引用 / 答非所问
- knowledge_gap：文档里确实没有这个内容
"""


class LoopEngine:
    def __init__(
        self,
        settings: Settings,
        store: DataStore,
        llm: LLMClient,
        embeddings: EmbeddingClient,
        skill_miner: SkillMiner,
        hook_engine: HookEngine,
        rule_engine: RuleEngine,
        feedback_collector: FeedbackCollector,
        strategy_evaluator: StrategyEvaluator,
        pi_runtime: PiAgentRuntimeClient | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.llm = llm
        self.embeddings = embeddings
        self.skill_miner = skill_miner
        self.hook_engine = hook_engine
        self.rule_engine = rule_engine
        self.feedback_collector = feedback_collector
        self.strategy_evaluator = strategy_evaluator
        self.pi_runtime = pi_runtime

    # ---------- Execute ----------
    async def record_trace(self, trace: dict[str, Any]) -> None:
        trace.setdefault("_id", "trace_" + uuid.uuid4().hex)
        trace.setdefault("created_at", datetime.now(timezone.utc).isoformat())
        await self.store.insert_trace(trace)

    # ---------- 完整循环 ----------
    async def run_cycle(
        self, progress_callback: Callable[[str, str], Awaitable[None]] | None = None
    ) -> dict[str, Any]:
        if not self.settings.loop_enabled:
            return {"skipped": True, "reason": "loop disabled"}

        started_at = datetime.now(timezone.utc)
        before = await self._artifact_counts()

        async def progress(stage: str, detail: str) -> None:
            if progress_callback is not None:
                await progress_callback(stage, detail)

        # Observe
        await progress("observe", "正在读取显式反馈、隐式行为和 Verifier 信号")
        pending = await self.feedback_collector.pending()
        bad_cases = [p for p in pending if p.get("signal") in BAD_SIGNALS]
        signal_counts = dict(Counter(str(p.get("signal", "unknown")) for p in pending))
        report: dict[str, Any] = {
            "cycle_id": "loop_cycle_" + uuid.uuid4().hex[:12],
            "started_at": started_at.isoformat(),
            "observed": len(pending), "bad_cases": len(bad_cases), "signals": signal_counts,
        }

        # Reflect
        await progress("reflect", f"正在归因 {len(bad_cases)} 个 bad cases")
        reflect = await self._reflect(bad_cases)
        report["reflect"] = reflect

        # Adapt
        await progress("adapt", "正在回放历史 Trace 并生成 Skill / Hook / Rule 候选")
        adaptations = await self._adapt(reflect, bad_cases)
        report["adaptations"] = adaptations

        # Deploy
        await progress("deploy", "正在依据人在环阶段审核、灰度发布或保留候选")
        report["deployed"] = await self._deploy()

        # 消费已处理反馈
        await self.feedback_collector.consume([p["_id"] for p in pending])
        after = await self._artifact_counts()
        completed_at = datetime.now(timezone.utc)
        report.update({
            "completed_at": completed_at.isoformat(),
            "duration_ms": int((completed_at - started_at).total_seconds() * 1000),
            "before": before, "after": after,
            "changes": {key: after[key] - before[key] for key in before},
            "summary": self._cycle_summary(len(pending), len(bad_cases), adaptations, report["deployed"]),
            "next_action": self._next_action(len(pending), adaptations),
        })
        await progress("complete", report["summary"])
        logger.info("Loop 循环完成: %s", report)
        return report

    async def _artifact_counts(self) -> dict[str, int]:
        skills = await self.store.list_skills()
        hooks = await self.store.list_hooks()
        rules = await self.store.list_rules()
        return {
            "skills": len(skills), "active_skills": sum(s.get("status") == "active" for s in skills),
            "pending_skills": sum(s.get("status") == "pending" for s in skills),
            "hooks": len(hooks), "rules": len(rules),
            "experiments": await self.store.count("experiments"),
            "strategy_versions": await self.store.count("strategy_versions"),
        }

    @staticmethod
    def _cycle_summary(observed: int, bad_cases: int, adaptations: list[dict[str, Any]], deployed: dict[str, Any]) -> str:
        deployed_total = sum(int(deployed.get(key, 0)) for key in ("skills", "hooks", "rules"))
        if observed == 0:
            return "本轮没有待处理反馈；已完成策略健康检查和生命周期维护。"
        return f"已分析 {observed} 条反馈（{bad_cases} 个 bad case），生成 {len(adaptations)} 个候选，发布 {deployed_total} 个策略产物。"

    @staticmethod
    def _next_action(observed: int, adaptations: list[dict[str, Any]]) -> str:
        if observed == 0:
            return "先在学生端完成几次问答并提交有帮助/需改进反馈，再触发 Loop 查看行为变化。"
        if adaptations:
            return "检查下方新生成的 Skill/Rule/Hook；人在环中阶段需要管理员审核后才会生效。"
        return "当前反馈尚未形成稳定策略候选；继续积累相似问题和纠错样本。"

    async def _reflect(self, bad_cases: list[dict[str, Any]]) -> dict[str, Any]:
        if not bad_cases:
            return {"root_causes": {}, "suggestions": []}
        # 确定性建议：从 badcase 携带的违规规则(detail.rule)抽取，保证 Adapt 一定有产出
        suggestions = self._deterministic_suggestions(bad_cases)
        root_causes: dict[str, Any] = {}
        # 尝试 pi Reflect Agent；不可用时回退 Python LLM，再失败则启发式。
        try:
            case_text = "\n".join(f"- Q: {c.get('query', '')}\n  A: {c.get('answer', '')[:150]}" for c in bad_cases[:10])
            prompt = REFLECT_PROMPT.format(cases=case_text)
            data = None
            if self.pi_runtime is not None:
                data = await self.pi_runtime.run_json(
                    "reflect", "你是 Loop 反思助手，只提出候选建议，不得直接发布策略。", prompt,
                    timeout_seconds=self.settings.pi_runtime_timeout_reflect,
                )
            if not isinstance(data, dict):
                msg = ChatMessage.user(prompt)
                data = await self.llm.complete_json(
                    [ChatMessage.system("你是 Loop 反思助手。"), msg], temperature=0.0
                )
            if isinstance(data, dict):
                root_causes = data.get("root_causes") or {}
                existing = {s.get("detail", "") for s in suggestions}
                for extra in (data.get("suggestions") or []):
                    if extra.get("detail") and extra.get("detail") not in existing:
                        existing.add(extra["detail"])
                        suggestions.append(extra)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Reflect LLM 失败(%s)，使用启发式归因", exc)
        if not root_causes:
            root_causes = self._heuristic_root_causes(bad_cases)
        return {"root_causes": root_causes, "suggestions": suggestions}

    @staticmethod
    def _heuristic_root_causes(bad_cases: list[dict[str, Any]]) -> dict[str, Any]:
        causes = Counter()
        for c in bad_cases:
            if c.get("signal") == "verifier_fail":
                causes["generation"] += 1
            elif c.get("signal") == "correction":
                causes["retrieval"] += 1
            else:
                causes["knowledge_gap"] += 1
        return dict(causes)

    @staticmethod
    def _deterministic_suggestions(bad_cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """从 badcase 的 detail.rule 抽取确定性 rubric 规则建议（带部门）。"""
        suggestions: list[dict[str, Any]] = []
        seen: set[str] = set()
        for c in bad_cases:
            detail = c.get("detail") or {}
            rule = (detail.get("rule") or "").strip()
            if rule and rule not in seen:
                seen.add(rule)
                suggestions.append(
                    {"type": "rule", "title": rule[:20], "detail": rule, "dept_id": detail.get("dept_id", "")}
                )
        return suggestions

    async def _adapt(self, reflect: dict[str, Any], bad_cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
        adaptations: list[dict[str, Any]] = []
        # 1) Skill 挖掘（从近期 trace 聚类）
        try:
            traces = await self.store.list_recent_traces(limit=500)
            queries = [t.get("query", "") for t in traces]
            vecs = await self.embeddings.embed(queries)
            emb_map = {q: v for q, v in zip(queries, vecs)}
            drafts = await self.skill_miner.mine(traces, emb_map)
            for d in drafts:
                await self.stage_skill(d, traces)
                adaptations.append({"type": "skill", "id": d["_id"], "name": d.get("name"), "auto_activated": False})
        except Exception as exc:  # noqa: BLE001
            logger.warning("Skill 挖掘失败: %s", exc)

        # 2) Rule / Hook 建议（来自 Reflect）
        for s in (reflect.get("suggestions") or [])[:50]:
            s_type = s.get("type", "rule")
            dept_id = s.get("dept_id", "")
            if s_type == "rule":
                rule = {
                    "_id": "rule_" + uuid.uuid4().hex,
                    "name": "auto_rule",
                    "scope": "department" if dept_id else "global",
                    "dept_id": dept_id,
                    "content": s.get("detail", ""),
                    "priority": 50,
                    "status": "pending",
                    "auto_generated": True,
                    "confidence": 0.6,
                    "created_by": "loop_engine",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
                await self.rule_engine.register(rule)
                adaptations.append({"type": "rule", "id": rule["_id"], "dept_id": dept_id, "auto_activated": False})
            elif s_type == "hook":
                hook = {
                    "_id": "hook_" + uuid.uuid4().hex,
                    "name": "auto_hook",
                    "scope": "global",
                    "trigger": {"intent_patterns": [s.get("title", "")]},
                    "action": {"type": "cross_dept_retrieval"},
                    "status": "pending",
                    "auto_generated": True,
                    "confidence": 0.6,
                    "created_by": "loop_engine",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
                await self.hook_engine.register(hook)
                adaptations.append({"type": "hook", "id": hook["_id"], "auto_activated": False})
        await self._maintain_skill_lifecycle()
        return adaptations

    async def stage_skill(self, skill: dict[str, Any], traces: list[dict[str, Any]]) -> None:
        """Record a candidate and its paired replay before either automatic or manual release."""
        family = [s for s in await self.store.list_skills()
                  if s.get("name") == skill.get("name") and s.get("dept_id", "") == skill.get("dept_id", "")]
        skill["_id"] = "skill_" + uuid.uuid4().hex
        skill.pop("replaces", None)
        skill["version"] = await self.store.reserve_skill_version(
            self._family_key(skill), max((int(s.get("version", 1)) for s in family), default=0))
        active = [s for s in family if s.get("status") == "active"]
        predecessor = max(active, key=lambda s: int(s.get("version", 1)), default=None)
        if predecessor:
            skill["replaces"] = predecessor["_id"]
        replay = await self.strategy_evaluator.replay_skill(skill, traces, predecessor=predecessor)
        skill.update(status="pending", auto_generated=True, replay=replay, gray_percent=self.settings.loop_gray_percent,
                     experiment_id="exp_" + uuid.uuid4().hex)
        skill.setdefault("scope", "department" if skill.get("dept_id") else "global")
        skill["metrics"] = {"trigger_count": 0, "success_count": 0, "success_rate": 0.0}
        await self.skill_miner.register(skill)
        await self.store.upsert("experiments", {
            "_id": skill["experiment_id"], "artifact_id": skill["_id"], "artifact_type": "skill",
            "version": skill["version"], "gray_percent": skill["gray_percent"], "status": "pending_review",
            "replay": replay, "created_at": datetime.now(timezone.utc).isoformat(),
        })
        await self._snapshot_strategy(skill, "candidate_created")

    @staticmethod
    def _family_key(skill: dict[str, Any]) -> str:
        return json.dumps([skill.get("dept_id") or "", skill.get("name") or ""], ensure_ascii=False)

    async def _claim_trial(self, skill: dict[str, Any], trial_id: str) -> bool:
        family = self._family_key(skill)
        if await self.store.claim_skill_trial(family, trial_id):
            return True
        row = await self.store.get("strategy_families", family)
        owner = (row or {}).get("trial_id")
        other = await self.store.get("experiments", owner) if owner else None
        if other and other.get("status") in {"rolled_back", "promoted"}:
            await self.store.change_fields("strategy_families", family, {"trial_id": owner}, {"trial_id": None})
            return await self.store.claim_skill_trial(family, trial_id)
        return False

    async def activate_skill(self, skill: dict[str, Any]) -> bool:
        if skill.get("status") == "active":
            return True
        if skill.get("status") != "pending":
            return False
        if skill.get("auto_generated"):
            replay = skill.get("replay") or {}
            if replay.get("passed") is not True or not replay.get("sample_count"):
                return False
            trial = await self.store.get("experiments", skill.get("experiment_id", ""))
            if not trial or trial.get("artifact_id") != skill["_id"] or trial.get("version") != skill["version"]:
                return False
            if trial.get("status") not in {"pending_review", "running"}:
                return False
            if not await self._claim_trial(skill, trial["_id"]):
                return False
            # Re-read after claiming the family. Another worker might have promoted
            # a sibling between our eligibility check and winning this slot.
            active = [s["_id"] for s in await self.store.list_skills(status="active")
                      if self._family_key(s) == self._family_key(skill)]
            if set(active) - {skill["_id"]} != ({skill["replaces"]} if skill.get("replaces") else set()):
                await self.store.change_fields("strategy_families", self._family_key(skill),
                                               {"trial_id": trial["_id"]}, {"trial_id": None})
                return False
            if not await self.store.change_fields("experiments", trial["_id"], {"status": trial["status"]}, {"status": "running"}):
                return False
        if not await self.store.change_fields("skills", skill["_id"], {"status": "pending"}, {"status": "active"}):
            current = await self.store.get_skill(skill["_id"])
            return bool(current and current.get("status") == "active")
        skill["status"] = "active"
        await self._snapshot_strategy(skill, "activated")
        return True

    async def promote_skill(self, skill: dict[str, Any]) -> bool:
        """End a reviewed canary after both arms have comparable completed outcomes."""
        experiment = await self.store.get("experiments", skill.get("experiment_id", ""))
        if (skill.get("status") != "active" or not experiment or experiment.get("artifact_id") != skill["_id"]
                or experiment.get("version") != skill.get("version")):
            return False
        if experiment.get("status") == "promoted":
            return True
        if experiment.get("status") not in {"running", "promoting"}:
            return False
        if experiment["status"] == "running":
            scores = await self._trial_scores(experiment)
            if not scores or scores["treatment_success"] < scores["control_success"]:
                return False
            if not await self.store.change_fields("experiments", experiment["_id"], {"status": "running"},
                                                  {**scores, "status": "promoting"}):
                return False
        if not await self.store.change_fields("skills", skill["_id"], {"status": "active", "experiment_id": experiment["_id"]},
                                              {"gray_percent": 1.0}):
            return False
        skill["gray_percent"] = 1.0
        if previous_id := skill.get("replaces"):
            await self.store.change_fields("skills", previous_id, {"status": "active"},
                                           {"status": "deprecated", "deprecated_by": skill["_id"]})
        if await self.store.change_fields("experiments", experiment["_id"], {"status": "promoting"},
                                          {"status": "promoted", "promoted_at": datetime.now(timezone.utc).isoformat()}):
            await self._snapshot_strategy(skill, "promoted")
        return True

    async def _deploy(self) -> dict[str, Any]:
        """Deploy：高置信度自动生效（人在环上/环外），否则留待审核。"""
        threshold = self.settings.hook_high_confidence
        phase = self.settings.loop_phase
        auto = phase == "human_out_of_loop"
        deployed: dict[str, Any] = {"skills": 0, "hooks": 0, "rules": 0}

        if phase == "human_in_loop":
            deployed["rolled_back"] = await self._rollback_failed_experiments()
            return deployed

        for skill in await self.store.list_skills(status="pending"):
            if skill.get("auto_generated"):
                score = (skill.get("replay") or {}).get("candidate_score", 0)
                eligible = auto or score >= self.settings.skill_sandbox_min_success
            else:
                eligible = auto or skill.get("confidence", 0) >= threshold
            if eligible and await self.activate_skill(skill):
                deployed["skills"] += 1
        for hook in await self.store.list_hooks(status="pending"):
            if not hook.get("auto_generated") and (auto or hook.get("confidence", 0) >= threshold):
                hook["status"] = "active"
                await self.store.upsert_hook(hook)
                deployed["hooks"] += 1
        for rule in await self.store.list_rules(status="pending"):
            if not rule.get("auto_generated") and (auto or rule.get("confidence", 0) >= threshold):
                rule["status"] = "active"
                await self.store.upsert_rule(rule)
                deployed["rules"] += 1
        rolled_back = await self._rollback_failed_experiments()
        deployed["rolled_back"] = rolled_back
        return deployed

    async def _snapshot_strategy(self, artifact: dict[str, Any], reason: str) -> None:
        snapshot = copy.deepcopy(artifact)
        await self.store.upsert("strategy_versions", {
            "_id": f"strategy_version_{artifact.get('_id')}_{artifact.get('version', 1)}_{uuid.uuid4().hex[:8]}",
            "artifact_id": artifact.get("_id"), "artifact_type": "skill",
            "version": artifact.get("version", 1), "reason": reason, "snapshot": snapshot,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })

    async def _trial_scores(self, experiment: dict[str, Any]) -> dict[str, Any] | None:
        query = {"artifact_id": experiment["artifact_id"]}
        if "version" in experiment:
            query.update(experiment_id=experiment["_id"], version=experiment["version"])
        rows = await self.store.find("strategy_executions", query)
        complete = [r for r in rows if isinstance(r.get("success"), bool)
                    and r.get("experiment_id") in {None, "", experiment["_id"]}]
        treatment = [r["success"] for r in complete if r.get("group") == "treatment"]
        control = [r["success"] for r in complete if r.get("group") == "control"]
        minimum = max(1, self.settings.loop_rollback_min_samples)
        if min(len(treatment), len(control)) < minimum:
            return None
        return {"treatment_success": sum(treatment) / len(treatment), "control_success": sum(control) / len(control),
                "treatment_count": len(treatment), "control_count": len(control),
                "sample_count": len(treatment) + len(control), "updated_at": datetime.now(timezone.utc).isoformat()}

    async def _rollback_failed_experiments(self) -> int:
        rolled_back = 0
        for experiment in await self.store.find("experiments", {"status": {"$in": ["running", "rolling_back", "promoting"]}}):
            if experiment["status"] == "promoting":
                skill = await self.store.get_skill(experiment["artifact_id"])
                if skill:
                    await self.promote_skill(skill)
                continue
            if experiment["status"] == "running":
                scores = await self._trial_scores(experiment)
                if not scores:
                    continue
                worse = scores["treatment_success"] + self.settings.loop_rollback_margin < scores["control_success"]
                if not await self.store.change_fields("experiments", experiment["_id"], {"status": "running"},
                                                      {**scores, "status": "rolling_back" if worse else "running"}) or not worse:
                    continue
            skill = await self.store.get_skill(experiment["artifact_id"])
            if skill:
                expected = {"status": "active", "experiment_id": skill.get("experiment_id")}
                if "version" in experiment:
                    expected.update(experiment_id=experiment["_id"], version=experiment["version"])
                if "version" in experiment or not skill.get("experiment_id"):
                    await self.store.change_fields("skills", skill["_id"], expected, {
                        "status": "deprecated", "rollback_reason": "treatment_underperformed_control"})
            if await self.store.change_fields("experiments", experiment["_id"], {"status": "rolling_back"}, {"status": "rolled_back"}):
                rolled_back += 1
        return rolled_back

    async def _maintain_skill_lifecycle(self) -> None:
        skills = await self.store.list_skills(status="active")
        running_ids = {e["artifact_id"] for e in await self.store.find("experiments", {
            "status": {"$in": ["running", "promoting", "rolling_back"]}})}
        protected = running_ids | {s.get("replaces") for s in skills if s["_id"] in running_ids}
        # 合并建议：触发模式高度重叠且 action 相同。
        existing = {
            (p.get("kind"), tuple(sorted(p.get("skill_ids", []))))
            for p in await self.store.find("strategy_proposals", {"status": "pending"})
        }
        for i, left in enumerate(skills):
            if left["_id"] in protected:
                continue
            left_patterns = set(left.get("trigger", {}).get("intent_patterns", []))
            metrics = left.get("metrics") or {}
            created_raw = left.get("created_at") or ""
            try:
                created = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
            except ValueError:
                created = datetime.now(timezone.utc)
            if metrics.get("trigger_count", 0) < 5 and created < datetime.now(timezone.utc) - timedelta(days=14):
                left["status"] = "stale"
                left["stale_reason"] = "14天内触发量不足5次"
                await self.store.upsert_skill(left)
                continue
            if metrics.get("trigger_count", 0) >= 20 and metrics.get("success_rate", 1.0) < 0.6:
                key = ("split", (left.get("_id"),))
                if key not in existing:
                    await self._proposal("split", [left.get("_id")], "高频但成功率低，建议按查询簇拆分")
                left["status"] = "stale"
                left["stale_reason"] = "连续高频触发但成功率低于60%"
                await self.store.upsert_skill(left)
                continue
            for right in skills[i + 1:]:
                right_patterns = set(right.get("trigger", {}).get("intent_patterns", []))
                union = left_patterns | right_patterns
                overlap = len(left_patterns & right_patterns) / len(union) if union else 0.0
                ids = tuple(sorted([left.get("_id"), right.get("_id")]))
                if overlap > 0.8 and left.get("action") == right.get("action") and ("merge", ids) not in existing:
                    await self._proposal("merge", list(ids), f"触发 Jaccard={overlap:.2f} 且工作流一致")

    async def _proposal(self, kind: str, skill_ids: list[str], reason: str) -> None:
        await self.store.upsert("strategy_proposals", {
            "_id": "proposal_" + uuid.uuid4().hex, "kind": kind, "skill_ids": skill_ids,
            "reason": reason, "status": "pending", "created_at": datetime.now(timezone.utc).isoformat(),
        })

    async def stats(self) -> dict[str, Any]:
        fb = await self.feedback_collector.stats()
        traces = await self.store.list_recent_traces(limit=1000)
        skills = await self.store.list_skills()
        return {
            "feedback": fb,
            "trace_count": len(traces),
            "skill_count": len(skills),
            "active_skills": sum(1 for s in skills if s.get("status") == "active"),
        }
