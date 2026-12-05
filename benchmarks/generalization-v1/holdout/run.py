"""Replay the preregistered conversations through the public offline SDK."""
import argparse
import asyncio
import hashlib
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
SUITE = HERE.parent
ROOT = SUITE.parents[1]
RUBRIC_HASH = "cb0cb937d4e99b0bff33f2909fa43d551725acdcf169a28a99f085ae4ba45b95"
sys.path.insert(0, str(ROOT / "backend"))
from wenshu import open_documents


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def frozen_bytes(path, expected):
    # Git checkouts may convert newlines. Only ingest the exact bytes originally scored.
    raw = path.read_bytes()
    lf = raw.replace(b"\r\n", b"\n")
    for candidate in (raw, lf, lf.replace(b"\n", b"\r\n")):
        if hashlib.sha256(candidate).hexdigest() == expected.lower():
            return candidate
    raise ValueError(f"输入材料已改变：{path.name}")


async def replay(pack, cases, reviewed):
    rows = []
    async with open_documents(pack) as client:
        for case, turns in cases:
            session_id = None
            for number, (query, _, _) in enumerate(turns, 1):
                reply = await client.ask(query, session_id=session_id)
                session_id = reply.session_id
                current = {
                    "case": case, "turn": number, "query": query, "answer": reply.answer,
                    "status": reply.verification.status,
                    "citations": [{"file_name": c.file_name, "snippet": c.snippet} for c in reply.citations],
                }
                previous = reviewed[(case, number)]
                known = all(current[key] == previous[key] for key in ("answer", "status", "citations"))
                current["pass"] = previous["pass"] if known else None
                current["reason"] = previous["reason"] if known else "输出已变化，须按冻结标准重新判读。"
                rows.append(current)
    return rows


async def run():
    rubric = HERE / "rubric.json"
    if sha256(rubric) != RUBRIC_HASH:
        raise ValueError("题目或评分规则字节已改变。")
    reference = read(HERE / "development.json")
    fingerprints = reference["fingerprints"]
    sources = sorted((SUITE / "travel").glob("*.txt"))
    overlay = ROOT / "examples/travel-policy/policy.json"
    if {p.name for p in sources} != {name for name in fingerprints if name.endswith(".txt")}:
        raise ValueError("五份原文的文件集合已改变。")
    documents = {p.name: frozen_bytes(p, fingerprints[p.name]) for p in sources}
    policy = frozen_bytes(overlay, fingerprints[overlay.name])
    cases = read(rubric)["cases"]
    report = {"rubric_sha256": RUBRIC_HASH, "policy_scope_sha256": sha256(ROOT / "backend/app/policy_scope.py"),
              "arms": {}}
    with TemporaryDirectory(prefix="wenshu-travel-holdout-") as temp:
        for arm in ("auto", "configured"):
            pack = Path(temp) / arm
            (pack / "travel").mkdir(parents=True)
            for name, content in documents.items():
                (pack / "travel" / name).write_bytes(content)
            manifest = read(SUITE / "document-pack.json")
            if arm == "configured":
                manifest["policy"] = "policy.json"
                (pack / "policy.json").write_bytes(policy)
            (pack / "document-pack.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
            reviewed = {(r["case"], r["turn"]): r for r in reference["arms"][arm]["rows"]}
            rows = await replay(pack, cases, reviewed)
            completed = {case for case, _ in cases if all(r["pass"] is True for r in rows if r["case"] == case)}
            report["arms"][arm] = {"cases_passed": len(completed), "cases": len(cases),
                                   "turns_passed": sum(r["pass"] is True for r in rows), "turns": len(rows),
                                   "ungraded_turns": sum(r["pass"] is None for r in rows), "rows": rows}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, help="write fresh responses and grades as JSON")
    args = parser.parse_args()
    report = asyncio.run(run())
    if args.report:
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for arm, result in report["arms"].items():
        print(f"{arm}: {result['cases_passed']}/{result['cases']} cases, "
              f"{result['turns_passed']}/{result['turns']} turns, {result['ungraded_turns']} awaiting review")
    return 1 if any(arm["ungraded_turns"] for arm in report["arms"].values()) else 0


if __name__ == "__main__":
    sys.exit(main())
