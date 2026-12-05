"""Check a disposable deployment using its HTTP API and the bundled manual fixtures."""
import argparse
from pathlib import Path
import time

import httpx


def data(response: httpx.Response):
    response.raise_for_status()
    body = response.json()
    assert body["code"] == 0, body["message"]
    return body["data"]


def login(client: httpx.Client, username: str, password: str):
    token = data(client.post("auth/login", json={"username": username, "password": password}))["token"]
    client.headers["Authorization"] = f"Bearer {token}"


def upload(client: httpx.Client, kit: Path):
    data(client.post("departments", json={"id": "support", "name": "Support"}))
    with (kit / "Demo-A10.html").open("rb") as manual:
        job_id = data(client.post("documents/upload", data={"dept_id": "support"},
                                  files={"file": ("Demo-A10.html", manual, "text/html")}))["job_id"]
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        job = data(client.get(f"documents/jobs/{job_id}"))
        if job["status"] == "completed":
            print("Worker indexed Demo-A10.html", flush=True)
            return
        assert job["status"] != "failed", job["result"]
        time.sleep(0.5)
    raise TimeoutError("Worker did not finish the upload")


def verify(client: httpx.Client):
    documents = data(client.get("documents", params={"dept_id": "support", "status": "active"}))
    names = {doc["_id"]: doc["source"]["file_name"] for doc in documents}
    assert sorted(names.values()) == ["Demo-A1.html", "Demo-A10.html"], names
    login(client, "student", "student123")
    for model, fact in [("Demo-A1", "Cell-14"), ("Demo-A10", "Cell-28")]:
        answer = data(client.post("chat", json={"query": f"{model} 随机附带的电池是什么型号？"}))
        assert fact in answer["answer"], answer["answer"]
        citations = answer["citations"]
        assert {names[c["doc_id"]] for c in citations} == {model + ".html"}, citations
        assert any(fact in c["snippet"] for c in citations), citations
        print(f"{model}: {fact} ({model}.html)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["upload", "verify"])
    parser.add_argument("--url", default="http://web:3000")
    parser.add_argument("--kit", type=Path, default=Path("/kit"))
    args = parser.parse_args()
    with httpx.Client(base_url=f"{args.url}/api/v1/", timeout=60, trust_env=False) as client:
        login(client, "admin", "admin123")
        if args.stage == "upload":
            upload(client, args.kit)
        else:
            verify(client)
