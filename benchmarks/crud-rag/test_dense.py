import importlib.util
import sqlite3
import unittest

import numpy as np


@unittest.skipUnless(all(importlib.util.find_spec(p) for p in ("onnxruntime", "tokenizers")),
                     "Install the optional BGE evaluation dependencies")
class DenseTests(unittest.TestCase):
    def test_resume_requires_same_ordered_batch(self):
        from dense import DIMENSION, encode_records

        class FakeEncoder:
            calls = 0

            def encode(self, texts):
                self.calls += 1
                out = np.zeros((len(texts), DIMENSION), dtype=np.float32)
                out[:, self.calls] = 1
                return out

        encoder = FakeEncoder()
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE batches (digest TEXT PRIMARY KEY, vectors BLOB NOT NULL)")
        texts = {i: str(i) for i in range(9)}
        first, hits = encode_records(texts, "documents", encoder, db)
        self.assertEqual((encoder.calls, hits), (2, 0))
        second, hits = encode_records(dict(reversed(list(texts.items()))), "documents", encoder, db)
        self.assertEqual((encoder.calls, hits), (2, 9))
        np.testing.assert_equal(first[0], second[0])
        third, hits = encode_records(dict(texts, late="longer"), "documents", encoder, db)
        self.assertEqual((encoder.calls, hits), (3, 8))
        self.assertFalse(np.array_equal(first[8], third[8]))

    def test_scoring_keeps_ties_stable_and_reports_reversals(self):
        from dense import rank_blend, score_row, summarize

        ranked = [(i, 10.0 - i * 0.2) for i in range(6)]
        self.assertEqual(rank_blend(ranked, [0.1] * 6), [0, 1, 2, 3, 4])
        q = np.array([1.0, 0.0], dtype=np.float32)
        vectors = {i: np.array([float(i == 5), float(i != 5)], dtype=np.float16) for i in range(6)}
        row = dict(qid="example", split="dev", source_count=2, gold=[[[0]], [[5]]], ranked=ranked)
        result = score_row(row, vectors, q)
        self.assertFalse(result["bm25"]["all"])
        self.assertTrue(result["blend"]["all"])
        metrics = summarize([result])["dev-2doc"]
        self.assertEqual((metrics["gains"], metrics["losses"], metrics["fully_mapped"]), (1, 0, 1))
