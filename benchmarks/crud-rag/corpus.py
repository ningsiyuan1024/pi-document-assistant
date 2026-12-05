"""Read the pinned official CRUD-RAG Chinese QA split and complete retrieval corpus."""
from __future__ import annotations

from hashlib import sha1, sha256
import json

REVISION = "1aace383994e1f68efa12cf2a8e2dadfb4102ceb"
CORPUS_TREE = "feb919dfdf20fc6af69986fbf2b78fba26cc9662"
SPLIT_SHA256 = "b199fb281ac526c1c8da7364cad7ea22b7f6fe1d4167e511edbdda8ad3bd943a"
TASKS = ("questanswer_1doc", "questanswer_2docs", "questanswer_3docs")


def git_hash(kind, payload):
    return sha1(kind + b" " + str(len(payload)).encode() + b"\0" + payload).digest()


def verified_shards(directory):
    paths = sorted(directory.iterdir(), key=lambda p: p.name.encode())
    tree = bytearray()
    for path in paths:
        blob = path.read_bytes().replace(b"\r\n", b"\n")
        tree.extend(b"100644 " + path.name.encode() + b"\0" + git_hash(b"blob", blob))
    if git_hash(b"tree", tree).hex() != CORPUS_TREE:
        raise ValueError("Unrecognized corpus tree. Use all unmodified files from the pinned revision.")
    return paths


def passages(path):
    # Keep physical line boundaries. Python str.splitlines() would split on
    # additional Unicode control characters that occur in these news records.
    with path.open(encoding="utf-8") as stream:
        for line_no, line in enumerate(stream, 1):
            body = line.strip()
            if body:
                yield line_no, body


def questions(path):
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    if sha256(raw).hexdigest() != SPLIT_SHA256:
        raise ValueError("Expected the official paper experiment split.")
    split = json.loads(raw)
    for n, task in enumerate(TASKS, 1):
        for ordinal, row in enumerate(split[task]):
            yield {
                "qid": f"{task}/{ordinal}", "source_count": n, "question": row["questions"],
                "event": row["event"], "sources": [row[f"news{i}"] for i in range(1, n + 1)],
            }
