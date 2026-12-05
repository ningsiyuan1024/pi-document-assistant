"""Bracket one k6 run with observed Kubernetes endpoints and per-Pod request counters."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
from urllib.parse import quote

from prometheus_client.parser import text_string_to_metric_families
from compare_results import attest, parse_report


def counter(text, department):
    values = [s.value for family in text_string_to_metric_families(text) for s in family.samples
              if s.name == "wenshu_dept_agent_requests_total" and s.labels.get("dept") == department]
    return sum(int(value) for value in values)


def snapshot(args):
    kube = [args.kubectl, "--context", args.context, "--namespace", args.namespace, "--request-timeout=10s"]
    def get(*parts):
        return subprocess.check_output([*kube, "get", *parts], text=True, encoding="utf-8")
    def resource(*parts):
        return json.loads(get(*parts, "-o", "json"))
    deployment = resource("deployment", args.deployment)
    expected = args.replicas
    state = deployment["status"]
    if (state.get("observedGeneration") != deployment["metadata"]["generation"]
            or deployment["spec"]["replicas"] != expected
            or any(state.get(k) != expected for k in ("replicas", "readyReplicas", "updatedReplicas", "availableReplicas"))):
        raise ValueError("Deployment does not have the requested stable, ready replica count")
    service = resource("service", args.service)
    labels = deployment["spec"]["selector"]["matchLabels"]
    selector = ",".join(f"{k}={v}" for k, v in sorted(labels.items()))
    replica_sets = resource("replicasets", "-l", selector)["items"]
    def owned_by(obj, owners):
        return any(r.get("controller") and r["uid"] in owners for r in obj["metadata"].get("ownerReferences", []))
    owners = {rs["metadata"]["uid"] for rs in replica_sets if owned_by(rs, {deployment["metadata"]["uid"]})}
    pods = [p for p in resource("pods", "-l", selector)["items"]
            if owned_by(p, owners) and not p["metadata"].get("deletionTimestamp")]
    slices = resource("endpointslices", "-l", "kubernetes.io/service-name=" + args.service)["items"]
    endpoints = {e.get("targetRef", {}).get("uid") for sl in slices for e in sl.get("endpoints", [])
                 if e.get("conditions", {}).get("ready") is True}
    if len(pods) != expected or {p["metadata"]["uid"] for p in pods} != endpoints:
        raise ValueError("Service ready endpoints do not match all requested deployment Pods")
    def observe(pod):
        name = pod["metadata"]["name"]
        path = f"/api/v1/namespaces/{quote(args.namespace, safe='')}/pods/{quote(name, safe='')}:8000/proxy/metrics"
        restarts = {c["name"]: c["restartCount"] for c in pod["status"]["containerStatuses"]}
        images = {c["name"]: c["imageID"] for c in pod["status"]["containerStatuses"]}
        return pod["metadata"]["uid"], {"name": name, "restarts": restarts, "images": images,
                                       "requests": counter(get("--raw", path), args.dept)}
    with ThreadPoolExecutor(max_workers=4) as pool:
        counters = dict(pool.map(observe, pods))
    template = json.dumps(deployment["spec"]["template"], separators=(",", ":"), sort_keys=True)
    return {"utc": datetime.now(timezone.utc).isoformat(), "deployment": deployment["metadata"]["uid"],
            "service": service["metadata"]["uid"], "template_sha256": hashlib.sha256(template.encode()).hexdigest(),
            "namespace": args.namespace, "context": args.context, "pods": counters}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("context", "namespace", "deployment", "service", "dept"):
        parser.add_argument("--" + field, required=True)
    parser.add_argument("--replicas", type=int, choices=[1, 20], required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--kubectl", default="kubectl")
    parser.add_argument("--k6", default="k6")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Use a new output path for each run")
    before = snapshot(args)
    env = {**os.environ, "VUS": "200", "LOAD_EXECUTOR": "constant-vus", "TOPOLOGY": "kubernetes",
           "DEPT_ID": args.dept, "REPLICAS": str(args.replicas), "RESULT_FILE": str(args.output.resolve())}
    result = subprocess.run([args.k6, "run", str(Path(__file__).with_name("department-agent.js"))], env=env)
    after = snapshot(args)
    _, metrics = parse_report(args.output)
    payload = json.loads(args.output.read_text(encoding="utf-8"))
    payload["run"]["pod_evidence"] = {"before": before, "after": after}
    tmp = args.output.with_suffix(".attested.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(args.output)
    print(attest(before, after, metrics.requests, args.replicas))
    raise SystemExit(result.returncode)
