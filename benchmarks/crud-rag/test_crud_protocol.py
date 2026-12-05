from __future__ import annotations

import tempfile
import unittest
import importlib.util
from pathlib import Path

from corpus import passages
from evidence import covered, occurrences
from sparse_index import StaticBM25, bm25, build

spec = importlib.util.spec_from_file_location("crud_benchmark", Path(__file__).with_name("benchmark.py"))
benchmark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(benchmark)


class ProtocolTests(unittest.TestCase):
    def test_complete_spans_and_duplicate_alternatives(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first, second = root / "news_part_1", root / "news_part_2"
            first.write_text("甲\n\n乙 \t丙\n甲乙\n丁\n", encoding="utf-8")
            second.write_text("戊\n", encoding="utf-8")
            q = dict(qid="q", source_count=3, event="topic", sources=["甲乙", "丁戊", "不存在"])
            rows, audit = occurrences([first, second], [q])
        gold = rows[0]["gold"]
        self.assertEqual(gold, [[(0, 1), (2,)], [(3, 4)], []])
        self.assertEqual(covered(gold, [0, 3]), [False, False, False])
        self.assertEqual(covered(gold, [2, 3, 4]), [True, True, False])
        self.assertFalse(benchmark.best_possible(gold, 5))
        self.assertTrue(benchmark.best_possible(gold[:2], 3))
        self.assertFalse(benchmark.best_possible(gold[:2], 2))
        self.assertEqual(audit["has_cross_shard_occurrence"], 1)
        result = benchmark.summarize([dict(rows[0], ranked=[(2, 1.), (3, 1.), (4, 1.)])])
        self.assertEqual(next(iter(result.values()))["fully_mapped"], 0)

    def test_full_ranks_and_scores_match_stock_with_lexical_ties(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shard = root / "news_part_1"
            shard.write_text("乙方 设备\n风险 维修\n风险 维修\n设备 维修\n!!!\n退款 X-H1\n", encoding="utf8")
            raw = [{"_id": i, "content": text} for i, (_, text) in enumerate(passages(shard))]
            stock = bm25.BM25Index()
            stock.index(raw)
            build([shard], root / "index", 1)
            compact = StaticBM25(root / "index")
            for query in ["维修 设备", "乙方 设备 设备", "退款 X-H1", "维修", "!!!", "vocabulary_missing"]:
                for k in [0, 1, 3, 99]:
                    baseline = stock.search(query, k)
                    result = compact.search(query, k)
                    self.assertEqual([r["_id"] for r in baseline], [r[0] for r in result])
                    for ref, (_, score) in zip(baseline, result, strict=True):
                        self.assertAlmostEqual(ref["score"], score, places=12)
            del compact  # Windows requires releasing mapped files before removing the fixture.


if __name__ == "__main__":
    unittest.main()
