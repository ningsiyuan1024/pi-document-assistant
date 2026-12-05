"""Run the frozen suite through the public Python interface of the current checkout."""
import argparse
import asyncio
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from uuid import uuid4

from score import grade

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[1] / "backend"
sys.path.insert(0, str(BACKEND))


def read(path):
    return path.read_text(encoding="utf-8")


def digest(path):
    return hashlib.sha256(read(path).encode("utf-8")).hexdigest()


async def run():
    from app import __version__
    from wenshu import open_documents

    lock = json.loads(read(HERE / "lock.json"))
    paths = {"cases.json", "document-pack.json", "score.py", "run.py"}
    paths.update(p.relative_to(HERE).as_posix() for p in (HERE / "travel").rglob("*") if p.is_file())
    if {name: digest(HERE / name) for name in paths} != lock:
        raise ValueError("Benchmark inputs changed. Compare against the frozen lock.json.")
    suite = json.loads(read(HERE / "cases.json"))
    docs = {name: read(HERE / name) for name in paths if name.startswith("travel/")}
    rows = []
    async with open_documents(HERE / "document-pack.json") as client:
        for case in suite["cases"]:
            session = str(uuid4())
            for number, turn in enumerate(case["turns"], 1):
                row = {"case": case["id"], "group": case["group"], "turn": number, "query": turn["query"]}
                try:
                    reply = (await client.ask(turn["query"], session_id=session)).model_dump()
                    row.update(answer=reply["answer"], status=reply["verification"]["status"],
                               citations=[{"file_name": c["file_name"], "snippet": c["snippet"]} for c in reply["citations"]])
                    row["issues"] = grade(turn, reply, docs, suite)
                except Exception as exc:
                    row["error"] = type(exc).__name__
                    row["issues"] = [str(exc) or type(exc).__name__]
                rows.append(row)
    failed = {row["case"] for row in rows if row["issues"]}
    return {"benchmark": "generalization-v1", "lock_sha256": digest(HERE / "lock.json"),
            "backend_version": __version__, "runtime": "checkout/offline/python-sdk",
            "cases_passed": len(suite["cases"]) - len(failed), "cases": len(suite["cases"]),
            "turns_passed": sum(not r["issues"] for r in rows), "turns": len(rows),
            "request_errors": sum("error" in r for r in rows), "rows": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, help="write all observed answers, citations, and grading issues")
    args = parser.parse_args()
    report = asyncio.run(run())
    if args.report:
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    totals = Counter(row["group"] for row in report["rows"])
    passed = Counter(row["group"] for row in report["rows"] if not row["issues"])
    for group, total in totals.items():
        print(f"{group}: {passed[group]}/{total}")
    print(f"Cases {report['cases_passed']}/{report['cases']}; turns {report['turns_passed']}/{report['turns']}; request errors {report['request_errors']}")
    sys.exit(2 if report["request_errors"] else int(report["cases_passed"] != report["cases"]))
