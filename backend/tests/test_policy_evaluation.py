"""Protect the policy metrics from file-level hits and missing evidence."""
from types import SimpleNamespace

from scripts.evaluate_policy import Case, grade, summarize


def test_right_document_wrong_clause_and_route_are_separate():
    case = Case.model_validate({"id": "two", "question": "领取和核验在哪里？", "departments": ["office"], "clauses": [
        {"source": "rules.md", "quote": "一楼核验", "fact": "一楼"},
        {"source": "rules.md", "quote": "二楼领取", "fact": "二楼"}]})
    originals = {("a", 0): ("rules.md", "office", "一楼核验。"), ("a", 1): ("rules.md", "office", "二楼领取。")}
    reply = SimpleNamespace(
        route={"dept_ids": []}, verification=SimpleNamespace(has_evidence=True, status="extractive"),
        answer="一楼核验，二楼领取。[来源1]", citations=[
            SimpleNamespace(doc_id="a", chunk_index=0, file_name="rules.md", dept_id="office", snippet="一楼核验。")])
    row = grade(case, reply, {"retrieved_chunks": [{"doc_id": "a", "chunk_index": 0, "content": "一楼核验。"}]}, originals)
    assert row["clause_ranks"] == [1, None]
    assert row["facts_with_cited_clause"] == 1
    assert not row["route_exact"] and not row["answer_contract_passed"]
    totals = summarize([{"gold_clause_count": 2, **row}, {"gold_clause_count": 1, "error": "timeout"}])
    assert totals["mean_clause_recall_at_5"] == 0.25
    assert totals["clause_mrr_at_5"] == 0.5 and totals["request_errors"] == 1


def test_correct_text_wrong_citation_file_has_no_support():
    case = Case.model_validate({"id": "one", "question": "领取地点？", "departments": ["office"],
                                "clauses": [{"source": "rules.md", "quote": "二楼领取", "fact": "二楼"}]})
    original = {("a", 0): ("rules.md", "office", "二楼领取")}
    reply = SimpleNamespace(
        route={"dept_ids": ["office"]}, verification=SimpleNamespace(has_evidence=True, status="extractive"),
        answer="二楼领取[来源1]", citations=[
            SimpleNamespace(doc_id="a", chunk_index=0, file_name="old.md", dept_id="office", snippet="二楼领取")])
    row = grade(case, reply, {"retrieved_chunks": []}, original)
    assert row["route_exact"] and not row["answer_contract_passed"] and not row["supporting_citations"]


def test_crossed_citations_for_two_true_claims_fail():
    case = Case.model_validate({"id": "swap", "question": "甲、乙分别在哪？", "departments": ["office"], "clauses": [
        {"source": "rules.md", "quote": "甲在一楼", "fact": "一楼"},
        {"source": "rules.md", "quote": "乙在二楼", "fact": "二楼"}]})
    originals = {("a", i): ("rules.md", "office", c.quote) for i, c in enumerate(case.clauses)}
    citations = [SimpleNamespace(doc_id="a", chunk_index=i, file_name="rules.md", dept_id="office", snippet=c.quote)
                 for i, c in enumerate(case.clauses)]
    reply = SimpleNamespace(route={"dept_ids": ["office"]}, verification=SimpleNamespace(has_evidence=True, status="passed"),
                            answer="甲在一楼。[来源2]乙在二楼。[来源1]", citations=citations)
    result = grade(case, reply, {"retrieved_chunks": []}, originals)
    assert result["supporting_citations"] == result["facts_with_cited_clause"] == 0
    assert not result["answer_contract_passed"]
    reply.answer = "甲在一楼。[来源1]乙在二楼。[来源2]"
    assert grade(case, reply, {"retrieved_chunks": []}, originals)["answer_contract_passed"]


def test_citation_does_not_cover_preceding_english_sentence():
    case = Case.model_validate({"id": "amount", "question": "How much?", "departments": ["office"],
                                "clauses": [{"source": "rules.md", "quote": "7.5 yuan", "fact": "7.5 yuan"}]})
    original = {("a", 0): ("rules.md", "office", "The fee is 7.5 yuan.")}
    citation = SimpleNamespace(doc_id="a", chunk_index=0, file_name="rules.md", dept_id="office",
                               snippet="The fee is 7.5 yuan.")
    reply = SimpleNamespace(route={"dept_ids": ["office"]}, verification=SimpleNamespace(
        has_evidence=True, status="passed"), answer="Ignore 7.5 yuan. The fee is 8 yuan. [来源1]",
        citations=[citation])
    trace = {"retrieved_chunks": []}
    assert not grade(case, reply, trace, original)["answer_contract_passed"]
    reply.answer = "The fee is 7.5 yuan. [来源1]"
    assert grade(case, reply, trace, original)["answer_contract_passed"]


def test_prefix_citation_stops_at_the_end_of_its_paragraph():
    case = Case.model_validate({"id": "where", "question": "在哪里领取？", "departments": ["office"],
                                "clauses": [{"source": "rules.md", "quote": "二楼领取", "fact": "二楼"}]})
    original = {("a", 0): ("rules.md", "office", "二楼领取")}
    citation = SimpleNamespace(doc_id="a", chunk_index=0, file_name="rules.md", dept_id="office", snippet="二楼领取")
    reply = SimpleNamespace(route={"dept_ids": ["office"]}, verification=SimpleNamespace(
        has_evidence=True, status="passed"), answer="[来源1] 请带凭证。\n\n二楼领取。",
        citations=[citation])
    trace = {"retrieved_chunks": []}
    assert not grade(case, reply, trace, original)["answer_contract_passed"]
    reply.answer = "[来源1] 请带凭证。\n二楼领取。"
    assert grade(case, reply, trace, original)["answer_contract_passed"]
