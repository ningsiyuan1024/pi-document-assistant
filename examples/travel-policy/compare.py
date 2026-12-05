"""Compare an opt-in policy overlay with the frozen, document-only SDK run."""
import argparse
import asyncio
import importlib.util
import json
import shutil
import sys
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

HERE = Path(__file__).resolve().parent
FROZEN = HERE.parents[1] / "benchmarks" / "generalization-v1"
sys.path.insert(0, str(FROZEN))
spec = importlib.util.spec_from_file_location("frozen_run", FROZEN / "run.py")
frozen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(frozen)


def write_pack(root):
    shutil.copytree(FROZEN / "travel", root / "travel")
    for source in (FROZEN / "travel").glob("*.txt"):
        if (root / "travel" / source.name).read_bytes() != source.read_bytes():
            raise ValueError(f"Copied document bytes differ: {source.name}")
    manifest = json.loads(frozen.read(FROZEN / "document-pack.json"))
    manifest["policy"] = "policy.json"
    (root / "document-pack.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    shutil.copyfile(HERE / "policy.json", root / "policy.json")


async def compare():
    # The original runner verifies every frozen input against its lock first.
    baseline = await frozen.run()

    from wenshu import open_documents

    suite = json.loads(frozen.read(FROZEN / "cases.json"))
    docs = {p.relative_to(FROZEN).as_posix(): frozen.read(p) for p in (FROZEN / "travel").glob("*.txt")}
    rows = []
    with TemporaryDirectory(prefix="wenshu-travel-policy-") as directory:
        root = Path(directory)
        write_pack(root)
        async with open_documents(root) as client:
            for case in suite["cases"]:
                session = uuid4().hex
                for number, turn in enumerate(case["turns"], 1):
                    row = {"case": case["id"], "group": case["group"], "turn": number, "query": turn["query"]}
                    try:
                        reply = (await client.ask(turn["query"], session_id=session)).model_dump()
                        row.update(answer=reply["answer"], status=reply["verification"]["status"],
                                   citations=[{"file_name": c["file_name"], "snippet": c["snippet"]}
                                              for c in reply["citations"]])
                        row["issues"] = frozen.grade(turn, reply, docs, suite)
                    except Exception as exc:
                        row["error"] = type(exc).__name__
                        row["issues"] = [str(exc) or type(exc).__name__]
                    rows.append(row)
    failed = {row["case"] for row in rows if row["issues"]}
    configured = {**baseline, "runtime": "checkout/offline/python-sdk/opt-in-policy",
                  "cases_passed": len(suite["cases"]) - len(failed),
                  "turns_passed": sum(not row["issues"] for row in rows),
                  "request_errors": sum("error" in row for row in rows), "rows": rows}
    return {"document_only": baseline, "configured": configured}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--report", type=Path)
    action.add_argument("--prepare-pack", type=Path, help="materialize a configured pack in a new directory")
    args = parser.parse_args()
    if args.prepare_pack:
        args.prepare_pack.mkdir(parents=True)
        write_pack(args.prepare_pack)
        print(args.prepare_pack.resolve())
        return
    report = asyncio.run(compare())
    if args.report:
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for track, result in report.items():
        groups = Counter(row["group"] for row in result["rows"])
        passed = Counter(row["group"] for row in result["rows"] if not row["issues"])
        print(f"{track}: {result['cases_passed']}/{result['cases']} cases, {result['turns_passed']}/{result['turns']} turns, "
              f"{result['request_errors']} request errors")
        for group, total in groups.items():
            print(f"  {group}: {passed[group]}/{total}")
        for row in result["rows"]:
            if track == "configured" and row["issues"]:
                print(f"  {row['case']}#{row['turn']}: {', '.join(row['issues'])}")
    sys.exit(2 if any(track["request_errors"] for track in report.values()) else
             int(report["configured"]["turns_passed"] != report["configured"]["turns"]))


if __name__ == "__main__":
    main()
