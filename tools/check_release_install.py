"""Exercise the installed release with a document supplied by the caller."""
from __future__ import annotations

import argparse
import asyncio
import json
from importlib.metadata import version
from pathlib import Path
import socket
import subprocess
import sys
import tempfile

import httpx

import app
from scripts.eval_document_chat import DEFAULT_SUITE
from scripts.local_demo import DEFAULT_DOCUMENTS
import wenshu


def verified_source(reply, expected_term, expected_file):
    assert expected_term in reply.answer
    assert reply.trace_id and reply.verification.status == "extractive"
    for index, citation in enumerate(reply.citations, 1):
        if citation.file_name == expected_file and expected_term in citation.snippet:
            assert f"[来源{index}]" in reply.answer
            return {"file_name": citation.file_name, "chunk_index": citation.chunk_index}
    raise AssertionError("No citation to the caller's original file contains the expected term")


async def run_check(documents, question, expected_term, expected_file):
    async with wenshu.open_documents(documents) as local:
        embedded = verified_source(await local.ask(question), expected_term, expected_file)

    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryFile() as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "scripts.local_demo", "--documents", str(documents), "--port", str(port)],
            stdout=log, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        try:
            async with httpx.AsyncClient(base_url=base, trust_env=False) as http:
                for _ in range(160):
                    if process.poll() is not None:
                        break
                    try:
                        health = await http.get("/healthz", timeout=0.3)
                        if health.is_success:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.1)
                else:
                    raise RuntimeError("Installed service did not become healthy")
                assert process.poll() is None, "Installed service exited before it became healthy"

                login = await http.post("/api/v1/auth/login", json={"username": "student", "password": "student123"})
                login.raise_for_status()
                http.headers["Authorization"] = "Bearer " + login.json()["data"]["token"]
                remote = wenshu.DocumentClient(http)
                served = verified_source(await remote.ask(question), expected_term, expected_file)
        except Exception:
            log.seek(0)
            print(log.read().decode("utf-8", errors="replace"), file=sys.stderr)
            raise
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
    return {"embedded": embedded, "http": served}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, help="expected installed distribution version")
    parser.add_argument("--documents", type=Path, required=True)
    parser.add_argument("--question", required=True)
    parser.add_argument("--expected-term", required=True)
    parser.add_argument("--expected-file", required=True)
    args = parser.parse_args()
    prefix = Path(sys.prefix).resolve()
    assert sys.prefix != sys.base_prefix, "Use an isolated installation environment"
    installed = {name: Path(path).resolve() for name, path in (
        ("sdk", wenshu.__file__), ("app", app.__file__), ("demo_documents", DEFAULT_DOCUMENTS),
        ("default_suite", DEFAULT_SUITE),
    )}
    assert all(path.exists() and path.is_relative_to(prefix) for path in installed.values()), installed
    assert version("wenshu-backend") == args.version
    checks = asyncio.run(run_check(args.documents.resolve(), args.question, args.expected_term, args.expected_file))
    print(json.dumps({"version": args.version, "installed": {k: str(v) for k, v in installed.items()},
                      **checks}, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
