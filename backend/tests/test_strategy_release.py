"""Govern automatic strategy releases by the replay and experiment that produced them."""
import asyncio
import os
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.api.router import api_router
from app.deps import build_container


def candidate():
    return {"_id": "v2", "name": "timing", "status": "pending", "version": 2, "scope": "global",
            "confidence": 0.99, "auto_generated": True, "experiment_id": "trial2", "replaces": "v1",
            "gray_percent": 0.5, "replay": {"sample_count": 1, "passed": True, "candidate_score": 1.0}}


@pytest.mark.parametrize("phase", ["human_on_loop", "human_out_of_loop"])
async def test_failed_replay_cannot_publish_in_deploy(fresh_container, phase):
    c = fresh_container
    c.settings.loop_phase = phase
    skill = candidate()
    skill["replay"] = {"sample_count": 5, "passed": False, "candidate_score": 0}
    await c.store.upsert_skill(skill)
    assert (await c.loop_engine._deploy())["skills"] == 0
    assert (await c.store.get_skill("v2"))["status"] == "pending"


async def test_unrelated_trial_cannot_rollback_current_revision(fresh_container):
    c = fresh_container
    c.settings.loop_rollback_min_samples = 1
    skill = candidate()
    await c.store.upsert_skill({**skill, "status": "active"})
    await c.store.upsert("experiments", {"_id": "trial2", "artifact_id": "v2", "version": 2, "status": "running"})
    for group in ["control", "treatment"]:
        await c.store.upsert("strategy_executions", {"_id": group, "artifact_id": "v2", "experiment_id": "trial1",
                                                      "version": 1, "group": group, "success": group == "control"})
    assert await c.loop_engine._rollback_failed_experiments() == 0
    assert (await c.store.get_skill("v2"))["status"] == "active"


async def test_human_reviewed_suggestion_does_not_change_live_skill(fresh_container):
    c = fresh_container
    c.settings.loop_phase = "human_in_loop"
    await c.store.upsert_skill({"_id": "skill_d_seed", "dept_id": "d", "status": "active", "rubric_rules": []})
    await c.loop_engine._adapt({"suggestions": [{"type": "rule", "dept_id": "d", "detail": "核对生效日"}]}, [])
    assert (await c.store.get_skill("skill_d_seed"))["rubric_rules"] == []
    proposed, = await c.store.list_rules(status="pending")
    assert proposed["content"] == "核对生效日"


def workflow(id_, query, version):
    return {"_id": id_, "name": "timing", "version": version, "status": "active", "scope": "global",
            "trigger": {"intent_patterns": ["截止"]}, "action": {"steps": [
                {"action": "retrieve", "params": {"query": query, "top_k": 6 + version}}]}}


async def test_canary_controls_keep_previous_workflow_and_promotion_requires_current_rows(fresh_container):
    c = fresh_container
    c.settings.loop_rollback_min_samples = 2
    old = workflow("v1", "previous", 1)
    new = {**workflow("v2", "candidate", 2), **candidate()}
    await c.store.upsert_skill(old)
    await c.store.upsert_skill(new)
    await c.store.upsert("experiments", {"_id": "trial2", "artifact_id": "v2", "version": 2, "status": "pending_review"})
    assert await c.loop_engine.activate_skill(new)
    assert not await c.loop_engine.promote_skill(new)
    groups = {}
    for number in range(100):
        user = str(number)
        plan = await c.skill_executor.prepare("截止", ["原问"], [old, new], user, user)
        row = await c.store.get("strategy_executions", plan.execution_ids[0])
        assert row["artifact_id"] == "v2"
        group = row["group"]
        groups.setdefault(group, set()).add(user)
        expected = "candidate" if group == "treatment" else "previous"
        assert plan.queries == ["原问", expected]
        await c.skill_executor.record_outcome(plan.execution_ids, True, "trace_" + user)
        if len(groups) == 2 and min(map(len, groups.values())) >= 2:
            break
    assert len(groups) == 2
    assert await c.loop_engine.promote_skill(new)
    assert await c.loop_engine.promote_skill(new)
    assert (await c.store.get("experiments", "trial2"))["status"] == "promoted"
    assert (await c.store.get_skill("v2"))["gray_percent"] == 1
    assert (await c.store.get_skill("v1"))["status"] == "deprecated"
    await c.store.record_skill_outcome("v1", True, "after-promotion")
    previous = await c.store.get_skill("v1")
    assert previous["status"] == "deprecated" and previous["metrics"]["success_count"] == 1


async def test_replay_uses_recorded_rewrite_and_predecessor_in_department(fresh_container):
    old = workflow("v1", "旧策略扩大检索", 1)
    new = {**workflow("v2", "新策略收窄范围", 2), "dept_id": "registry"}
    trace = {"_id": "local", "query": "截止", "rewritten_queries": ["截止日"], "department_scope": ["registry"]}
    replay = await fresh_container.strategy_evaluator.replay_skill(new, [
        {**trace, "_id": "other", "department_scope": ["accounts"]},
        {**trace, "_id": "pack_rule", "local_skill_path": False}, trace], predecessor=old)
    row, = replay["details"]
    assert row["trace_id"] == "local"
    assert replay["predecessor_id"] == "v1"
    assert (row["baseline_queries"], row["baseline_top_k"]) == (["截止日", "旧策略扩大检索"], 7)
    assert (row["candidate_queries"], row["candidate_top_k"]) == (["截止日", "新策略收窄范围"], 8)


@pytest.fixture(params=["memory", "live-mongo"])
async def release_store(request, settings):
    if request.param == "memory":
        yield build_container(settings.model_copy(deep=True))
        return
    if not (uri := os.getenv("FACT_PLANE_MONGODB_URI")):
        pytest.skip("Set FACT_PLANE_MONGODB_URI to exercise atomic release operations on Mongo")
    c = build_container(settings.model_copy(update={
        "storage_mode": "mongo", "mongodb_uri": uri, "mongodb_db": "release_test_" + uuid4().hex}))
    await c.mongo.connect()
    try:
        yield c
    finally:
        await c.mongo.client.drop_database(c.settings.mongodb_db)
        await c.mongo.close()


async def test_racing_reviewers_one_canary_and_stale_completion(release_store):
    c = release_store
    old = workflow("v1", "old", 1)
    await c.store.upsert_skill(old)
    versions = await asyncio.gather(*(c.store.reserve_skill_version("family", 4) for _ in range(12)))
    assert sorted(versions) == list(range(5, 17))
    siblings = [{**candidate(), "_id": "candidate" + str(n), "version": n, "experiment_id": "trial" + str(n)}
                for n in versions]
    for item in siblings:
        await c.store.upsert_skill(item)
        await c.store.upsert("experiments", {"_id": item["experiment_id"], "artifact_id": item["_id"],
                                            "version": item["version"], "status": "pending_review"})
    results = await asyncio.gather(*(c.loop_engine.activate_skill(s) for s in siblings))
    assert sum(results) == 1
    winner = siblings[results.index(True)]
    # Recover a deployment stopped after claiming the rollback, before changing the skill.
    await c.store.change_fields("experiments", winner["experiment_id"], {"status": "running"}, {"status": "rolling_back"})
    assert await c.loop_engine._rollback_failed_experiments() == 1
    await asyncio.gather(*(c.store.record_skill_outcome(winner["_id"], n % 2 == 0, "timestamp") for n in range(20)))
    current = await c.store.get_skill(winner["_id"])
    assert current["status"] == "deprecated"
    assert current["metrics"]["trigger_count"] == 20 and current["metrics"]["success_rate"] == 0.5
    assert (await c.store.get_skill("v1"))["status"] == "active"
    loser = siblings[results.index(False)]
    assert await c.loop_engine.activate_skill(loser)


async def test_internal_candidates_require_evidence_or_admin_review(fresh_container):
    c = fresh_container
    c.settings.loop_phase = "human_out_of_loop"
    c.settings.internal_api_token = "local-test-token"
    await c.auth.seed_users()
    app = FastAPI()
    app.state.container = c
    app.include_router(api_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as http:
        for kind in ("hook", "rule", "skill"):
            reply = await http.post("/api/v1/internal/artifacts", headers={"X-Internal-Token": "local-test-token"},
                                    json={"type": kind, "name": "new", "trigger": "word", "confidence": 1.0})
            reply.raise_for_status()
            item = reply.json()["data"]
            assert item["status"] == "pending"
            deployed = await c.loop_engine._deploy()
            assert deployed[kind + "s"] == 0
            if kind != "skill":
                path = f"/api/v1/admin/policies/{kind}/{item['_id']}/approve"
                assert (await http.post(path)).status_code == 401
                admin = await http.post("/api/v1/auth/login", json={"username": "admin", "password": "admin123"})
                token = admin.json()["data"]["token"]
                approved = await http.post(path, headers={"Authorization": "Bearer " + token})
                assert approved.status_code == 200 and approved.json()["data"]["approved_by"]
