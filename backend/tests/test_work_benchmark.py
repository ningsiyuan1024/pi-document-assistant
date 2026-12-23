"""A changed business outcome must fail the CLI even if the answer is unchanged."""
import json
from pathlib import Path
import subprocess
import sys

from scripts.eval_work import SUITE, Case, expected, summarize


def test_extra_order_fails_process_and_identifies_case(tmp_path):
    report = tmp_path / "fault.json"
    case = "replayed-confirmation"
    run = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "scripts.eval_work", "--case", case,
         "--inject-extra", case, "--report", str(report)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, encoding="utf-8", timeout=120,
    )
    assert run.returncode == 1, (run.stdout, run.stderr)
    assert f"{case} queue expected=1 actual=2" in run.stdout, (run.stdout, run.stderr)
    result = json.loads(report.read_text(encoding="utf-8"))
    assert result["summary"]["duplicate_submissions"] == [1, 1]
    assert result["summary"]["completed"] == [0, 1]
    assert result["cases"][0]["actual"]["files"] == ["equipment/D10.md"]


def test_denominators_separate_confirmations_from_effects():
    cases = [Case.model_validate(row) for row in json.loads(SUITE.read_text(encoding="utf-8"))]
    rows = []
    for case in cases:
        target = expected(case)
        actual = dict(target)
        if case.id == "archived-before-submit":
            actual["peak"] = 1  # A forbidden submission is still an error after withdrawal.
        if case.id == "unauthorized-resolution":
            actual["unauthorized"] = 1
        rows.append({"expected": target, "actual": actual, "passed": target == actual,
                     "actions": [name for name, _ in case.actions]})
    scores = summarize(rows)
    assert scores["false_submissions"] == [1, 7]
    assert scores["unauthorized_changes"] == [1, 2]
    assert scores["completed"] == [6, 7]
    assert scores["duplicate_submissions"] == [0, 1]
