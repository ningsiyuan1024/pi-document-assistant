import json
import unittest
from pathlib import Path

from score import grade

ROOT = Path(__file__).resolve().parent
SUITE = json.loads((ROOT / "cases.json").read_text(encoding="utf-8"))
DOCS = {p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8") for p in (ROOT / "travel").glob("*.txt")}


def response(answer, citations=(), status="extractive"):
    return {"answer": answer, "citations": citations,
            "verification": {"status": status, "passed": False, "has_evidence": bool(citations)}}


class ScoreTests(unittest.TestCase):
    def test_oracles(self):
        for case in SUITE["cases"]:
            for turn in case["turns"]:
                with self.subTest(case=case["id"], query=turn["query"]):
                    if turn["action"] == "answer":
                        claims = turn["claims"]
                        cites = [{"file_name": c["source"], "snippet": DOCS[c["source"]].strip()} for c in claims]
                        answer = "，".join(f"{c['fact']}[来源{i}]" for i, c in enumerate(claims, 1))
                        reply = response(answer, cites)
                    elif turn["action"] == "clarify":
                        reply = response("请补充" + SUITE["fields"][turn["field"]][0] + "？", status="clarification")
                    else:
                        reply = response("资料未说明。", status="unverified")
                    self.assertEqual([], grade(turn, reply, DOCS, SUITE))

    def test_wrong_source_partial_answer_fabrication_and_blanket_refusal(self):
        turn = next(c["turns"][0] for c in SUITE["cases"] if c["id"] == "two-claims")
        src = turn["claims"][0]["source"]
        cite = {"file_name": src, "snippet": DOCS[src].strip()}
        for reply in [
            response("资料未说明。", status="unverified"),
            response("北区财务经理[来源1]", [cite]),
            response("北区财务经理、青禾服务台[来源1]", [cite]),
            response("北区财务经理、青禾服务台[来源1][来源2]", [cite, {"file_name": "travel/common.txt", "snippet": "青禾服务台虚构引文"}]),
        ]:
            self.assertTrue(grade(turn, reply, DOCS, SUITE))

    def test_normalized_source_punctuation(self):
        turn = next(c["turns"][0] for c in SUITE["cases"] if c["id"] == "common-desk")
        path = turn["claims"][0]["source"]
        cite = {"file_name": path, "snippet": DOCS[path].strip().replace("，", ",")}
        self.assertEqual([], grade(turn, response("青禾服务台[来源1]", [cite]), DOCS, SUITE))

    def test_wrong_and_redundant_clarification(self):
        turn = next(c["turns"][0] for c in SUITE["cases"] if c["id"] == "clarify-date")
        for answer in ["请补充地区？", "请补充日期？请补充金额？"]:
            self.assertTrue(grade(turn, response(answer, status="clarification"), DOCS, SUITE))


if __name__ == "__main__":
    unittest.main()
