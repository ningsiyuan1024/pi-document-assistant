import json
import os
import shutil
import subprocess
import sys

import pytest

from scripts.eval_document_chat import DEFAULT_SUITE, grade


@pytest.mark.parametrize(("marker", "change", "message"), [
    ("[来源2]", {}, "inline references"),
    ("[来源1]", {"doc_id": "other"}, "unknown document/chunk"),
    ("[来源1]", {"chunk_index": 1}, "unknown document/chunk"),
    ("[来源1]", {"dept_id": "visitors"}, "source 1"),
    ("[来源1]", {"snippet": "发放地点是西厅"}, "snippet missing"),
])
def test_plausible_answer_with_bad_citation_fails(marker, change, message):
    turn = {"status": "extractive", "contains": "西厅", "sources": ["通行证.txt"]}
    response = {
        "answer": f"{marker} 补领地点是西厅",
        "citations": [{"doc_id": "manual", "chunk_index": 0, "dept_id": "school", "snippet": "西厅", **change}],
        "verification": {"status": "extractive", "passed": False, "has_evidence": True},
    }
    originals = {("manual", 0): ("通行证.txt", "school", "补领地点是西厅")}
    assert any(message in issue for issue in grade(turn, response, originals))


def test_cli_marks_wrong_source_even_with_correct_answer(tmp_path):
    suite = json.loads(DEFAULT_SUITE.read_text(encoding="utf-8"))
    suite["cases"] = [next(c for c in suite["cases"] if c["id"] == "a1")]
    suite["cases"][0]["turns"][0]["sources"] = ["Demo-A10.html"]
    for doc in suite["documents"]:
        doc["path"] = str((DEFAULT_SUITE.parent / doc["path"]).resolve())
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(suite, ensure_ascii=False), encoding="utf-8")
    shutil.copyfile(DEFAULT_SUITE.with_name("applicability.json"), tmp_path / "applicability.json")
    report = tmp_path / "results.json"
    result = subprocess.run(
        [sys.executable, "-m", "scripts.eval_document_chat", "--suite", str(path), "--report", str(report)],
        cwd=DEFAULT_SUITE.parents[2], capture_output=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"},
        timeout=120,
    )
    assert result.returncode == 1, result.stderr
    assert "FAIL a1 turn 1" in result.stdout
    row, = json.loads(report.read_text(encoding="utf-8"))
    assert "Cell-14" in row["response"]["answer"]
    assert any("Demo-A1.html" in issue and "Demo-A10.html" in issue for issue in row["issues"])
