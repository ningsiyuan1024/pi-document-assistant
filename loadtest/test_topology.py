"""Negative controls for Kubernetes scaling evidence. Run with Python's unittest."""
import copy
import unittest

from compare_results import check_pods
from kubernetes_run import counter


def sample(replicas):
    before = {"deployment": "deployment-uid", "service": "service-uid", "template_sha256": "same",
              "context": "local-test", "namespace": "isolated", "pods": {}}
    for i in range(replicas):
        before["pods"][str(i)] = {"name": f"pod-{i}", "images": {"agent": "sha256:image"},
                                  "restarts": {"agent": 0}, "requests": 20}
    after = copy.deepcopy(before)
    for pod in after["pods"].values():
        pod["requests"] += 4
    return {"pod_evidence": {"before": before, "after": after}, "replicas": replicas,
            "workload": {"scenario": {"executor": "constant-vus", "vus": 200}}}


class TestTopology(unittest.TestCase):
    def test_dedicated_service_routes_to_all_ready_pods(self):
        check_pods(sample(1), sample(20), 4, 80)

    def test_one_pod_port_forward_cannot_pass_as_twenty(self):
        run = sample(20)
        after = run["pod_evidence"]["after"]
        for i, pod in enumerate(after["pods"].values()):
            pod["requests"] = 100 if i == 0 else 20
        with self.assertRaises(ValueError):
            check_pods(sample(1), run, 4, 80)

    def test_restart_background_load_wrong_model_or_workload_cannot_pass(self):
        for field in ("restarts", "requests", "images", "vus", "absent"):
            with self.subTest(field=field):
                run = sample(20)
                pod = run["pod_evidence"]["after"]["pods"]["0"]
                if field == "restarts":
                    pod[field]["agent"] += 1
                elif field == "requests":
                    pod[field] += 1
                elif field == "images":
                    for sample_ in run["pod_evidence"].values():
                        for item in sample_["pods"].values():
                            item["images"]["agent"] = "sha256:changed"
                elif field == "vus":
                    run["workload"]["scenario"]["vus"] = 20
                else:
                    run.pop("pod_evidence")
                with self.assertRaises(ValueError):
                    check_pods(sample(1), run, 4, 80)

    def test_metrics_count_selected_department_only(self):
        body = ('# TYPE wenshu_dept_agent_requests_total counter\n'
                'wenshu_dept_agent_requests_total{dept="support",status="success"} 7\n'
                'wenshu_dept_agent_requests_total{dept="support",status="error"} 2\n'
                'wenshu_dept_agent_requests_total{dept="other",status="success"} 15\n')
        self.assertEqual(counter(body, "support"), 9)
