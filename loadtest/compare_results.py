"""Report verified department-agent throughput and compare comparable scaling runs."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path


MAX_ERROR_RATE = 0.01
MAX_P95_MS = 8000
MIN_GAIN = 2.0


@dataclass(frozen=True)
class Result:
    requests: int
    useful_answers: int
    useful_rps: float
    error_rate: float
    p95_ms: float
    dropped_iterations: int
    useful_p95_ms: float | None

    def failures(self) -> list[str]:
        failures = []
        if self.useful_answers == 0:
            failures.append("no verified answers")
        if self.error_rate >= MAX_ERROR_RATE:
            failures.append("answer error rate must be below 1%")
        if self.p95_ms >= MAX_P95_MS:
            failures.append("request P95 must be below 8000 ms")
        if self.dropped_iterations:
            failures.append("k6 dropped iterations")
        return failures


def metric_values(summary):
    """Read k6 v2 machine summaries, handleSummary objects and flat legacy exports."""
    if "results" in summary:
        if summary.get("version") != "1.0.0":
            raise ValueError("unsupported k6 machine-readable summary version")
        return {metric["name"]: metric["values"] for metric in summary["results"]["metrics"]}
    return {name: metric.get("values", metric) for name, metric in summary["metrics"].items()}


def nonnegative(values, key):
    number = values[key]
    if isinstance(number, bool) or not isinstance(number, (float, int)) or not math.isfinite(number) or number < 0:
        raise ValueError(f"invalid k6 metric {key}: {number!r}")
    return number


def count(values):
    value = nonnegative(values, "count")
    if int(value) != value:
        raise ValueError(f"invalid k6 count: {value!r}")
    return int(value)


def p95(values):
    return nonnegative(values, "p95" if "p95" in values else "p(95)")


def parse_report(path: Path) -> tuple[dict | None, Result]:
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if "k6_summary" in payload and payload.get("schema_version") != 1:
        raise ValueError(f"{path}: unsupported department-agent report version")
    summary = payload.get("k6_summary", payload)
    metrics = metric_values(summary)
    requests = count(metrics["http_reqs"])
    if not requests:
        raise ValueError(f"{path}: no HTTP requests recorded")
    useful = metrics["useful_answers"]
    successful = count(useful)
    if successful > requests:
        raise ValueError(f"{path}: useful answer count exceeds request count")
    errors = metrics["answer_errors"]
    observed_error = nonnegative(errors, "rate" if "rate" in errors else "value")
    error_rate = (requests - successful) / requests
    if not math.isclose(observed_error, error_rate, abs_tol=1e-8):
        raise ValueError(f"{path}: answer error rate and request counts disagree")
    if "total" in errors and nonnegative(errors, "total") != requests:
        raise ValueError(f"{path}: answer error samples disagree with request count")
    if "passes" in errors and "fails" in errors:
        if nonnegative(errors, "passes") + nonnegative(errors, "fails") != requests:
            raise ValueError(f"{path}: answer error samples disagree with request count")

    if "rate" in useful:
        useful_rate = nonnegative(useful, "rate")
    else:
        if "results" in summary:
            seconds = nonnegative(summary["config"], "duration")
        else:
            seconds = nonnegative(summary["state"], "testRunDurationMs") / 1000
        if seconds <= 0:
            raise ValueError(f"{path}: run duration must be positive")
        useful_rate = successful / seconds
    if (useful_rate > 0) != (successful > 0):
        raise ValueError(f"{path}: useful RPS and useful answer count disagree")

    return payload.get("run"), Result(
        requests=requests, useful_answers=successful, useful_rps=useful_rate, error_rate=error_rate,
        p95_ms=p95(metrics["http_req_duration"]),
        dropped_iterations=count(metrics.get("dropped_iterations", {"count": 0})),
        useful_p95_ms=p95(metrics["useful_answer_duration"]) if successful else None,
    )


def require_comparable_runs(one: dict | None, twenty: dict | None) -> None:
    if not one or not twenty:
        raise ValueError("scaling comparison requires workload metadata written by department-agent.js")
    for metadata, required_replicas in [(one, 1), (twenty, 20)]:
        if metadata.get("topology") != "kubernetes" or metadata.get("replicas") != required_replicas:
            raise ValueError("scaling comparison needs reports declared as Kubernetes runs with 1 and 20 replicas")
        if not all(metadata.get(key) for key in ("dataset_id", "runtime_id", "target", "workload")):
            raise ValueError("scaling comparison requires dataset, runtime, target and workload identifiers")
    for key in ("target", "workload", "dataset_id", "runtime_id"):
        if one[key] != twenty[key]:
            raise ValueError(f"scaling runs differ in {key}")
    if one["workload"]["scenario"]["executor"] != "constant-vus":
        raise ValueError("scaling gain requires fixed VUs; arrival-rate runs cap offered throughput")


def attest(before, after, requests, replicas):
    for key in ("deployment", "service", "template_sha256", "namespace", "context"):
        if not before.get(key) or before[key] != after.get(key):
            raise ValueError(f"Cluster target changed during measurement: {key}")
    pods = before["pods"]
    if len(pods) != replicas or pods.keys() != after["pods"].keys():
        raise ValueError("Ready Pods changed during measurement")
    deltas = {}
    for uid, start in pods.items():
        end = after["pods"][uid]
        if any(start[k] != end[k] for k in ("images", "restarts", "name")):
            raise ValueError("A measured Pod changed image or restarted")
        deltas[uid] = end["requests"] - start["requests"]
    if min(deltas.values(), default=0) < 1 or sum(deltas.values()) != requests:
        raise ValueError("Pod counters must account for every k6 request and every replica must receive traffic")
    return deltas


def check_pods(one, twenty, one_count, twenty_count):
    for run, count in ((one, one_count), (twenty, twenty_count)):
        observed = run.get("pod_evidence") or {}
        if not observed.get("before") or not observed.get("after"):
            raise ValueError("Missing observed Pod counters; run both measurements with kubernetes_run.py")
        attest(observed["before"], observed["after"], count, run["replicas"])
        if run["workload"]["scenario"].get("vus") != 200:
            raise ValueError("The 1-to-20 acceptance requires 200 fixed VUs in both runs")
    before_one = one["pod_evidence"]["before"]
    before_twenty = twenty["pod_evidence"]["before"]
    for key in ("context", "namespace", "service", "deployment", "template_sha256"):
        if before_one[key] != before_twenty[key]:
            raise ValueError(f"Compared cluster runs must have the same {key}")
    images_one = {tuple(sorted(p["images"].items())) for p in before_one["pods"].values()}
    images_twenty = {tuple(sorted(p["images"].items())) for p in before_twenty["pods"].values()}
    if len(images_one) != 1 or images_one != images_twenty:
        raise ValueError("Compared Pods must run identical image digests")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("one", type=Path, help="inspect this report, or use it as the one-replica baseline")
    parser.add_argument("twenty", type=Path, nargs="?", help="matching 20-replica report")
    args = parser.parse_args()

    try:
        one_run, one = parse_report(args.one)
        if args.twenty is None:
            failures = one.failures()
            result = {"run": one_run, "metrics": asdict(one), "failures": failures, "passed": not failures}
        else:
            twenty_run, twenty = parse_report(args.twenty)
            require_comparable_runs(one_run, twenty_run)
            check_pods(one_run, twenty_run, one.requests, twenty.requests)
            failures = [f"{label}: {failure}" for label, run in (("one", one), ("twenty", twenty))
                        for failure in run.failures()]
            gain = twenty.useful_rps / one.useful_rps if one.useful_rps else None
            if gain is None or gain < MIN_GAIN:
                failures.append("verified throughput gain must be at least 2x")
            result = {
                "one": asdict(one), "twenty": asdict(twenty), "throughput_gain": gain,
                "failures": failures, "passed": not failures,
            }
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return int(bool(failures))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        parser.exit(2, f"Could not compare load-test results: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
