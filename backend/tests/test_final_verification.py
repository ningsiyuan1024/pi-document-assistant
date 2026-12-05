from unittest.mock import AsyncMock

import pytest

from app.api.routes.chat import _history_from_events, _history_from_traces
from app.harness.agents.verifier_agent import VerifierAgent
from app.harness.base import Answer, Citation, Intent


async def ingest(container, directory, dept="support", text="原配电池是 Cell-14。"):
    path = directory / f"{dept}.txt"
    path.write_text(text, encoding="utf-8")
    return await container.indexer.ingest(path, dept)


@pytest.mark.parametrize("verdict", [{"passed": True}, None])
async def test_model_references_follow_published_text(fresh_container, verdict):
    agents = fresh_container.orchestrator
    agents.answer_agent.llm = AsyncMock()
    agents.answer_agent.llm.complete.return_value = "周一[来源3]，周二[来源1]，周一[来源3]。"
    agents.verifier_agent.llm = AsyncMock()
    agents.verifier_agent.llm.complete_json.return_value = verdict
    chunks = [{"doc_id": name, "content": text} for name, text in
              [("pickup", "周二取件"), ("delivery", "送件时间未定"), ("intake", "周一受理")]]
    answer = await agents.verifier_agent.generate_verified(
        agents.answer_agent, "受理和取件时间？", chunks, rules=[], intent=Intent(),
    )
    assert answer.content == "周一[来源1]，周二[来源2]，周一[来源1]。"
    assert [citation.doc_id for citation in answer.citations] == ["intake", "pickup"]
    assert answer.verification["status"] == ("passed" if verdict else "unverified")
    prompt = agents.verifier_agent.llm.complete_json.call_args.args[0][-1]["content"]
    assert "[来源2] 送件时间未定" in prompt


@pytest.mark.parametrize("final_pass", [True, False])
async def test_final_rewrite_drives_trace_feedback_history_and_metrics(fresh_container, tmp_path, final_pass):
    c = fresh_container
    await ingest(c, tmp_path)
    await c.store.upsert_skill({
        "_id": "battery", "name": "电池", "scope": "global", "status": "active",
        "trigger": {"intent_patterns": ["电池"]},
    })
    drafts = ["第一稿[来源1]", "第二稿[来源1]", "第三稿[来源1]"]
    c.orchestrator.answer_agent.llm = AsyncMock()
    c.orchestrator.answer_agent.llm.complete.side_effect = drafts
    seen = []

    async def verdict(messages, **kwargs):
        draft = next(text for text in drafts if text in messages[-1]["content"])
        seen.append(draft)
        passed = final_pass and draft == drafts[-1]
        return {"passed": passed, "issues": [] if passed else [draft], "score": 0.9 if passed else 0.2}

    c.orchestrator.verifier_agent.llm = AsyncMock()
    c.orchestrator.verifier_agent.llm.complete_json.side_effect = verdict
    out = await c.orchestrator.answer("查电池", "battery-session", "reader", ["support"])
    assert seen == drafts
    if final_pass:
        assert out["answer"] == drafts[-1]
    else:
        assert out["citations"] == [] and "无法给出可靠答复" in out["answer"]
        assert all(draft not in str(out) for draft in drafts)
    assert out["verification"]["passed"] is final_pass
    assert out["verification"]["has_evidence"] is final_pass
    trace, = await c.store.find("traces")
    feedback, = await c.store.find("feedback")
    assert trace["answer"] == feedback["answer"] == out["answer"]
    assert trace["verification"] == feedback["detail"]["verification"] == out["verification"]
    assert trace["success"] is final_pass
    assert feedback["signal"] == ("verifier_pass" if final_pass else "verifier_fail")
    assert (await c.store.get_skill("battery"))["metrics"]["success_count"] == int(final_pass)
    execution, = await c.store.find("strategy_executions")
    assert execution["success"] is final_pass
    assert (await _history_from_events(c, "battery-session", "reader"))[-1]["verification"] == out["verification"]
    assert (await _history_from_traces(c, "battery-session"))[-1]["verification"] == out["verification"]


async def test_retrieval_evidence_and_model_verification_are_distinct(fresh_container, tmp_path):
    c = fresh_container
    empty = await c.orchestrator.answer("电池", dept_ids=["support"])
    assert empty["verification"]["status"] == "unverified"
    assert not empty["verification"]["has_evidence"] and not empty["verification"]["passed"]
    await ingest(c, tmp_path)
    excerpt = await c.orchestrator.answer("电池", dept_ids=["support"])
    assert excerpt["verification"]["status"] == "extractive"
    assert excerpt["verification"]["has_evidence"] and not excerpt["verification"]["passed"]
    assert excerpt["citations"][0]["snippet"] in excerpt["answer"]
    c.orchestrator.answer_agent.llm = AsyncMock()
    c.orchestrator.answer_agent.llm.complete.return_value = "原配电池是 Cell-14。[来源1]"
    unchecked = await c.orchestrator.answer("电池", dept_ids=["support"])
    assert unchecked["verification"]["status"] == "unverified"
    assert unchecked["verification"]["has_evidence"] and not unchecked["verification"]["passed"]
    signals = {f["signal"] for f in await c.store.find("feedback")}
    assert signals == {"verifier_unverified", "verifier_extractive"}


@pytest.mark.parametrize("bad_verdict", [{}, {"passed": "false"}, None])
async def test_malformed_verdict_and_untraceable_citation_do_not_pass(bad_verdict):
    llm = AsyncMock()
    llm.complete_json.return_value = bad_verdict
    verifier = VerifierAgent(llm)
    source = {"doc_id": "manual", "content": "Cell-14"}
    citation = Citation(doc_id="manual", snippet="Cell-14")
    answer = Answer(content="Cell-14[来源1]", citations=[citation])
    assert (await verifier.verify("电池", answer, [source])).status == "unverified"
    llm.complete_json.return_value = {"passed": True}
    answer.citations[0].snippet = "Cell-28"
    assert (await verifier.verify("电池", answer, [source])).status == "failed"


async def test_partial_department_cannot_be_verified_by_another_department(fresh_container, tmp_path, monkeypatch):
    c = fresh_container
    doc = await ingest(c, tmp_path)
    monkeypatch.setattr(c.settings, "dept_agents_enabled", True)
    item = {
        "answer": "原配电池是 Cell-14。[来源1]", "dept_ids": ["support"],
        "citations": [{"doc_id": doc["_id"], "chunk_index": 0, "snippet": "Cell-14", "dept_id": "support"}],
        "verification": {"status": "passed", "passed": True},
    }
    monkeypatch.setattr(c.orchestrator.dept_agent_client, "answer_many", AsyncMock(return_value=([item], ["other"])))
    out = await c.orchestrator.answer("电池", dept_ids=["support", "other"])
    verdict = out["verification"]
    assert verdict["partial"] and verdict["failed_departments"] == ["other"]
    assert verdict["status"] == "unverified" and verdict["passed"] is False
    assert verdict["has_evidence"] and out["retrieved_count"] == 1
    assert "原配电池是 Cell-14。[来源1]" in out["answer"]
    assert (await c.store.find("traces"))[0]["success"] is False


async def test_replay_excludes_clarification_and_respects_empty_document_scope(fresh_container, tmp_path):
    c = fresh_container
    await ingest(c, tmp_path)
    skill = {"trigger": {"intent_patterns": ["电池"]}}
    result = await c.strategy_evaluator.replay_skill(skill, [
        {"_id": "pending", "query": "电池", "verification": {"status": "clarification"}},
        {"_id": "empty", "query": "电池", "applicability": {"doc_ids": []}},
        {"_id": "excerpt", "query": "电池"},
    ])
    rows = result["details"]
    assert [r["trace_id"] for r in rows] == ["empty", "excerpt"]
    for column in ("baseline", "candidate"):
        assert rows[0][column + "_retrieved"] == 0
        assert rows[0][column + "_verification"]["status"] == "unverified"
        assert rows[1][column + "_verification"]["status"] == "extractive"
    assert result["candidate_score"] == 0 and not result["passed"]


async def test_department_merge_checks_final_text_and_renumbers_citations(fresh_container, tmp_path, monkeypatch):
    c = fresh_container
    monkeypatch.setattr(c.settings, "dept_agents_enabled", True)
    items = []
    for dept, text in [("support", "原配电池是 Cell-14。"), ("service", "备用电池是 Cell-28。")]:
        doc = await ingest(c, tmp_path, dept, text)
        items.append({
            "answer": text + "[来源1]", "dept_ids": [dept],
            "citations": [{"doc_id": doc["_id"], "chunk_index": 0, "snippet": text, "dept_id": dept}],
            "verification": {"status": "passed", "passed": True},
        })
    monkeypatch.setattr(c.orchestrator.dept_agent_client, "answer_many", AsyncMock(return_value=(items, [])))
    judge = AsyncMock()
    judge.complete_json.return_value = {"passed": False, "issues": ["合并的答案遗漏用户询问的条件"]}
    c.orchestrator.verifier_agent.llm = judge
    out = await c.orchestrator.answer("电池", dept_ids=["support", "service"])
    checked = judge.complete_json.await_args.args[0][-1]["content"]
    assert "原配电池是 Cell-14。[来源1]" in checked and "备用电池是 Cell-28。[来源2]" in checked
    assert "无法给出可靠答复" in out["answer"] and "Cell-" not in out["answer"] and not out["citations"]
    assert not out["verification"]["passed"] and out["verification"]["status"] == "failed"
    trace, = await c.store.find("traces")
    assert trace["answer"] == out["answer"] and trace["verification"] == out["verification"]


async def test_partial_merge_rechecks_active_origin_before_releasing_prose(fresh_container, tmp_path, monkeypatch):
    c = fresh_container
    doc = await ingest(c, tmp_path, dept="west", text="仅西区可见的原文。")
    bad = {"answer": "仅西区可见的原文。[来源1]", "dept_ids": ["east"],
           "citations": [{"doc_id": doc["_id"], "chunk_index": 0, "snippet": "仅西区可见的原文。", "dept_id": "east"}],
           "verification": {"status": "extractive"}}
    monkeypatch.setattr(c.settings, "dept_agents_enabled", True)
    monkeypatch.setattr(c.orchestrator.dept_agent_client, "answer_many", AsyncMock(return_value=([bad], ["south"])))
    out = await c.orchestrator.answer("查原文", dept_ids=["east", "south"])
    assert out["verification"]["status"] == "failed" and out["verification"]["partial"]
    assert out["citations"] == [] and "西区" not in out["answer"]


@pytest.mark.parametrize("departments_failed", [[], ["other"]])
async def test_merge_renders_only_referenced_canonical_excerpts(fresh_container, tmp_path, departments_failed):
    c = fresh_container
    doc = await ingest(c, tmp_path, text="领取点是北门。工作时间为周一至周五。")
    item = {
        "answer": "领取点是北门。[来源2] 周六全天开放。", "dept_ids": ["support"],
        "citations": [{"doc_id": doc["_id"], "chunk_index": 0, "dept_id": "support", "snippet": snippet}
                      for snippet in ["工作时间为周一至周五。", "领取点是北门。"]],
        "verification": {"status": "extractive"},
    }
    answer, _ = await c.orchestrator._merge_department_answers(
        "到哪里领取？", [item], departments_failed, [], ["support", "other"],
    )
    assert "[来源1] 领取点是北门。" in answer.content
    assert all(text not in answer.content for text in ("周六", "工作时间", "[来源2]"))
    assert [citation.snippet for citation in answer.citations] == ["领取点是北门。"]
    assert answer.verification["status"] == ("unverified" if departments_failed else "extractive")
    assert answer.verification["has_evidence"]


@pytest.mark.parametrize("status", ["passed", "extractive"])
async def test_partial_department_requires_its_own_inline_reference(fresh_container, tmp_path, status):
    c = fresh_container
    doc = await ingest(c, tmp_path, text="会议在一楼举行。")
    citation = {"doc_id": doc["_id"], "chunk_index": 0, "dept_id": "support", "snippet": "会议在一楼举行。"}
    items = [
        {"answer": "会议在一楼举行。[来源1]", "dept_ids": ["support"],
         "citations": [citation], "verification": {"status": "passed"}},
        {"answer": "改在三楼举行。", "dept_ids": ["support"], "citations": [citation],
         "verification": {"status": status}},
    ]
    answer, _ = await c.orchestrator._merge_department_answers("在哪里开会？", items, ["other"], [], ["support", "other"])
    assert answer.verification["partial"] and answer.verification["status"] == "failed"
    assert not answer.citations and "三楼" not in answer.content


@pytest.mark.parametrize(("status", "message"), [("clarification", "请提供型号。"), ("unverified", "资料未给出答案。")])
async def test_department_can_return_an_unanswered_question_without_references(fresh_container, status, message):
    item = {"answer": message, "dept_ids": ["support"], "citations": [], "verification": {"status": status}}
    answer, _ = await fresh_container.orchestrator._merge_department_answers("电池", [item], [], [], ["support"])
    assert message in answer.content and not answer.citations
    assert answer.verification["status"] == "unverified" and not answer.verification["has_evidence"]


async def test_replay_keeps_empty_department_scope(fresh_container, tmp_path):
    c = fresh_container
    await ingest(c, tmp_path, "service", "电池使用 Cell-14。")
    answer = await c.orchestrator.answer("电池", dept_ids=["empty"])
    assert answer["citations"] == []
    trace, = await c.store.find("traces")
    skill = {"_id": "compare", "trigger": {"intent_patterns": ["电池"]}}
    replay = await c.strategy_evaluator.replay_skill(skill, [trace])
    detail, = replay["details"]
    assert detail["baseline_retrieved"] == detail["candidate_retrieved"] == 0
