"""Check the addresses and selectors that will connect an installed Helm release."""
import argparse
from pathlib import Path
import subprocess

import yaml

CHART = Path(__file__).resolve().parent / "wenshu"


def render(helm, release, *options):
    return subprocess.run([helm, "template", release, str(CHART), *options],
                          text=True, encoding="utf-8", capture_output=True)


def check_release(helm, release, *options, pi=False, milvus=False):
    result = render(helm, release, *options)
    result.check_returncode()
    resources = [row for row in yaml.safe_load_all(result.stdout) if row]
    keyed = {(r["kind"], r["metadata"]["name"]): r for r in resources}
    assert len(keyed) == len(resources)
    deployments = {name: obj for (kind, name), obj in keyed.items() if kind == "Deployment"}
    services = {name: obj for (kind, name), obj in keyed.items() if kind == "Service"}
    prefix = f"{release}-wenshu"
    for service, obj in services.items():
        selectors = obj["spec"]["selector"]
        matches = [d for d in deployments.values()
                   if selectors.items() <= d["spec"]["template"]["metadata"]["labels"].items()]
        assert len(matches) == 1, service
    for (kind, name), obj in keyed.items():
        if kind == "HorizontalPodAutoscaler":
            assert obj["spec"]["scaleTargetRef"]["name"] in deployments, name
    backend = {}
    departments = []
    for name, obj in deployments.items():
        container, = obj["spec"]["template"]["spec"]["containers"]
        env = {item["name"]: item for item in container["env"]}
        for item in env.values():
            if "valueFrom" in item:
                assert item["valueFrom"]["secretKeyRef"]["name"] == "wenshu-runtime"
        if name.endswith("-pi"):
            assert env["BACKEND_URL"]["value"] == f"http://{prefix}-backend:8000"
            continue
        assert env["PI_AGENT_ENABLED"]["value"] == str(pi).lower()
        assert env["VECTOR_BACKEND"]["value"] == ("milvus" if milvus else "mongo")
        if milvus:
            assert env["MILVUS_URI"]["value"] == "http://indexer:19530"
        if pi:
            assert env["PI_AGENT_URL"]["value"].split("/")[2].split(":")[0] in services
        if name.endswith("-backend"):
            backend = env
        if "DEPT_ID" in env:
            departments.append((name, env["DEPT_ID"]["value"]))
            assert container["readinessProbe"]["httpGet"]["path"] == "/readyz"
            assert container["livenessProbe"]["httpGet"]["path"] == "/healthz"
    assert backend and departments
    for name, dept in departments:
        slug = dept.removeprefix("dept_").replace("_", "-")
        assert backend["DEPT_AGENT_URL_TEMPLATE"]["value"].format(slug=slug) == f"http://{name}:8000"
        assert name in services
    return keyed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--helm", default="helm")
    helm = parser.parse_args().helm
    subprocess.run([helm, "lint", "--strict", str(CHART)], check=True)
    first = check_release(helm, "first")
    second = check_release(helm, "second", "--set", "piAgent.enabled=true", "--set", "model.vectorBackend=milvus",
                           "--set", "model.milvusUri=http://indexer:19530", pi=True, milvus=True)
    assert first.keys().isdisjoint(second.keys())
    for setting in ("model.vectorBackend=milvus", "existingSecret="):
        rejected = render(helm, "bad", "--set", setting)
        assert rejected.returncode != 0
    print("Verified two rendered releases, service and HPA targets, credentials, probes, and two invalid configurations.")
