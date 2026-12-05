"""Evaluate decisions and follow-up questions on the complete official ShARC dev split."""
import argparse
import asyncio
from collections import Counter, defaultdict
import hashlib
import json
import logging
from pathlib import Path
import re
import sys
import tempfile
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from wenshu import open_documents

DEV_FILE = "sharc1-official/json/sharc_dev.json"
DEV_SHA256 = "0eec74dd58bedab89d52eb1cc9eb0282196c890c49fad72fd31d7682e15b590b"
LABELS = ("yes", "no", "irrelevant", "follow_up")


def public_input(sample):
    # The caller supplies only the four official input fields; labels never enter this function.
    parts = [sample["question"]]
    if sample["scenario"]:
        parts.append("My situation: " + sample["scenario"])
    for turn in sample["history"]:
        follow_up = turn.get("follow_up_question", turn.get("followup_question", ""))
        answer = turn.get("follow_up_answer", turn.get("followup_answer", ""))
        if not follow_up or not answer:
            raise ValueError("Unrecognized history record")
        parts.extend(("Prior question: " + follow_up, "Prior response: " + answer))
    parts.append("Reply Yes, No, or Irrelevant, or ask me the follow-up question needed to decide.")
    return "\n".join(parts)


def classify(text):
    cleaned = re.sub(r"\[来源\d+\]", "", text).strip()
    if cleaned.startswith("检索到的文档原文"):
        return "unresolved"
    decision = re.match(r"^(yes|no|irrelevant)(?:$|[.!,:;\s])", cleaned, re.I)
    if decision:
        return decision[1].casefold()
    if cleaned.endswith(("?", "？")) and len(cleaned.splitlines()) == 1:
        return "follow_up"
    return "unresolved"


def normalize_question(text):
    return " ".join(text.casefold().strip().rstrip("?？").split())


async def run(archive, root, row_file):
    with ZipFile(archive) as z:
        raw = z.read(DEV_FILE)
    if hashlib.sha256(raw).hexdigest() != DEV_SHA256:
        raise ValueError("Different ShARC dev split; labels and protocol must be reviewed")
    corpus = json.loads(raw)
    if len({row["utterance_id"] for row in corpus}) != len(corpus):
        raise ValueError("Duplicate case IDs")
    by_document = defaultdict(list)
    for row in corpus:
        by_document[row["snippet"]].append(row)
    confusion = {category: Counter() for category in LABELS}
    statuses = Counter()
    matched_follow_up = 0
    with row_file.open("w", encoding="utf-8") as output:
        for index, (snippet, rows) in enumerate(sorted(by_document.items()), 1):
            with tempfile.TemporaryDirectory(dir=root) as directory:
                source = Path(directory, "rule.txt")
                source.write_text(snippet, encoding="utf-8")
                async with open_documents(directory) as client:
                    for row in sorted(rows, key=lambda item: item["utterance_id"]):
                        gold = row["answer"].strip().casefold()
                        gold = gold if gold in LABELS[:3] else "follow_up"
                        question = public_input({k: row[k] for k in ("question", "scenario", "history")})
                        try:
                            reply = await client.ask(question, session_id=row["utterance_id"])
                            prediction = classify(reply.answer)
                            status = reply.verification.status
                            exact = (gold == prediction == "follow_up" and
                                     normalize_question(reply.answer) == normalize_question(row["answer"]))
                            matched_follow_up += int(exact)
                            detail = {"response_sha256": hashlib.sha256(reply.answer.encode()).hexdigest(),
                                      "citations": len(reply.citations), "status": status}
                        except Exception as exc:
                            prediction, status = "error", "request_error"
                            detail = {"exception_type": type(exc).__name__}
                        confusion[gold][prediction] += 1
                        statuses[status] += 1
                        output.write(json.dumps({"id": row["utterance_id"], "gold": gold, "predicted": prediction,
                                                 **detail}) + "\n")
            output.flush()
            if index % 10 == 0:
                print(f"{index}/{len(by_document)} rule texts complete", flush=True)
    correct = sum(confusion[c][c] for c in LABELS)
    return {"split": "official ShARC dev", "sha256": DEV_SHA256, "cases": len(corpus),
            "distinct_rule_texts": len(by_document), "distinct_source_urls": len({r["source_url"] for r in corpus}),
            "with_user_scenario": sum(bool(row["scenario"]) for row in corpus),
            "with_history": sum(bool(row["history"]) for row in corpus), "runtime": "offline public Python SDK",
            "context": "one workspace per supplied rule, independent session per utterance; prior turns supplied as input",
            "decision_correct": correct, "strict_decision_accuracy": correct / len(corpus),
            "exact_follow_up_questions": matched_follow_up, "confusion": confusion, "verification": statuses,
            "rows_sha256": hashlib.sha256(row_file.read_bytes()).hexdigest()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True, help="External directory for per-case results and temporary source")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    args.work.mkdir(parents=True, exist_ok=True)
    logging.disable(logging.WARNING)
    result = asyncio.run(run(args.archive, args.work, args.work / "decisions.jsonl"))
    args.report.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))
    raise SystemExit(int(result["verification"].get("request_error", 0) > 0))
