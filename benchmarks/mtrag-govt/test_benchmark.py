import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from benchmark import GOVT_COLLECTION, document_id, load_corpus, load_qrels, rank_maps, run, summarize


def write_jsonl(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


class BenchmarkTests(unittest.TestCase):
    def test_passage_offsets_are_removed_only_for_document_metrics(self):
        self.assertEqual(document_id("a47e1-2-2092"), "a47e1")
        for invalid in ("a47e1", "a47e1-x-255", "a47e1-402-255"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                document_id(invalid)

        self.assertEqual(
            rank_maps([
                {"id": "a-0-100", "doc_id": "a"},
                {"id": "a-30-140", "doc_id": "a"},
                {"id": "b-0-100", "doc_id": "b"},
            ]),
            ({"a-0-100": 1, "a-30-140": 2, "b-0-100": 3}, {"a": 1, "b": 2}),
        )

    def test_macro_recall_differs_from_hit_rate_and_unranked_labels_count(self):
        metrics = summarize([
            {"positive_passages": [{"rank": 4}, {"rank": None}]},
            {"positive_passages": [{"rank": 16}]},
        ], "positive_passages")
        self.assertEqual(metrics["at_10"]["queries_with_hit"], 1)
        self.assertEqual(metrics["at_10"]["positive_labels_retrieved"], 1)
        self.assertEqual(metrics["at_10"]["hit_rate"], 0.5)
        self.assertEqual(metrics["at_10"]["macro_recall"], 0.25)
        self.assertEqual(metrics["mrr_at_10"], 0.125)
        self.assertEqual(metrics["mrr"], 0.15625)

    def test_archive_and_qrels_integrity_checks(self):
        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder)
            for name, rows in (
                ("govt-document.jsonl.zip", [{"document_id": "a"}]),
                ("govt-passage.jsonl.zip", [{"_id": "b-0-5", "id": "b-0-5", "title": "", "text": "test"}]),
            ):
                with zipfile.ZipFile(cache / name, "w") as archive:
                    archive.writestr("govt.jsonl", "\n".join(map(json.dumps, rows)))
            with self.assertRaisesRegex(ValueError, "missing documents"):
                load_corpus(cache)

            qrels = cache / "qrels-dev.tsv"
            qrels.write_text("query-id\tcorpus-id\tscore\nq\ta-0-3\t0\nq\ta-2-5\t1\n", encoding="utf-8")
            positives, stats = load_qrels(qrels)
            self.assertEqual(positives, {"q": {"a-2-5"}})
            self.assertEqual(stats, {"rows": 2, "grades": {0: 1, 1: 1}})

    def test_actual_ranker_matches_terms_and_fails_the_rotated_control(self):
        terms = {"apple": "a", "banana": "b", "cherry": "c"}
        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder)
            for name, rows in (
                ("govt-document.jsonl.zip", [{"document_id": doc} for doc in terms.values()]),
                ("govt-passage.jsonl.zip", [
                    {"_id": f"{doc}-0-5", "id": f"{doc}-0-5", "title": word, "text": "policy"}
                    for word, doc in terms.items()
                ]),
            ):
                with zipfile.ZipFile(cache / name, "w") as archive:
                    archive.writestr("govt.jsonl", "\n".join(map(json.dumps, rows)))
            queries = [{"_id": f"conv-{doc}<::>1", "text": word} for word, doc in terms.items()]
            for name in ("govt_lastturn.jsonl", "govt_rewrite.jsonl"):
                write_jsonl(cache / name, queries)
            write_jsonl(cache / "generation-reference.jsonl", [
                {"Collection": GOVT_COLLECTION, "task_id": query["_id"],
                 "Answerability": ["ANSWERABLE"]} for query in queries
            ] + [{"Collection": GOVT_COLLECTION, "task_id": "conv-a<::>2", "Answerability": ["UNANSWERABLE"]}])
            (cache / "qrels-dev.tsv").write_text(
                "query-id\tcorpus-id\tscore\n" + "".join(
                    f"conv-{doc}<::>1\t{doc}-0-5\t1\n" for doc in terms.values()
                ), encoding="utf-8",
            )

            summary, results = run(cache, {"revision": "test"}, smoke=False)
            self.assertEqual(summary["variants"]["last_turn"]["passage"]["at_1"]["macro_recall"], 1)
            self.assertEqual(summary["variants"]["last_turn_rotated"]["passage"]["at_10"]["macro_recall"], 0)
            self.assertEqual(summary["empty_query_matches"], 0)
            self.assertEqual(summary["out_of_vocabulary_query_matches"], 0)
            self.assertEqual(summary["source_govt_tasks_by_answerability"], {"ANSWERABLE": 3, "UNANSWERABLE": 1})
            self.assertTrue(all("text" not in row for row in results))


if __name__ == "__main__":
    unittest.main()
