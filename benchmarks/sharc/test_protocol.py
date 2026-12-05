import importlib.util
from pathlib import Path


spec = importlib.util.spec_from_file_location("sharc_benchmark", Path(__file__).with_name("benchmark.py"))
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)


def test_quote_is_not_a_decision_and_refusal_is_not_a_follow_up():
    assert bench.classify("检索到的文档原文：\n[来源1] Yes, members qualify.") == "unresolved"
    assert bench.classify("现有文档未提供明确答案。") == "unresolved"
    assert bench.classify("No. [来源1]") == "no"
    assert bench.classify("Do you have a membership?") == "follow_up"


def test_request_uses_context_and_prior_turns_without_gold_evidence_or_hidden_answer():
    sample = {"question": "May I apply?", "scenario": "I have a membership.",
              "history": [{"follow_up_question": "Have you registered?", "follow_up_answer": "Yes"}],
              "answer": "held-out-decision", "evidence": ["hidden-annotation"]}
    message = bench.public_input(sample)
    assert all(expected in message for expected in ("May I apply?", "I have a membership.", "Have you registered?", "Yes"))
    assert "held-out-decision" not in message and "hidden-annotation" not in message
