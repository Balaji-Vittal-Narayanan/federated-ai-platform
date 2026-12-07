"""Kubernetes tool server (against a stand-in kubectl) and the LangGraph agent's Kubernetes skill."""
import json
import os

import pytest

from hub.common.a2a import send_message
from spokes.tech_ops import k8s_server as ks
from spokes.tech_ops.docker_agent import LANGGRAPH_AVAILABLE, findings_from, keyword_plan


@pytest.fixture
def kubectl():
    return ks.Kubectl()


@pytest.fixture
def with_metrics(monkeypatch):
    monkeypatch.setenv("FAKE_K8S_METRICS", "1")


def test_quantities():
    assert ks.cpu_millicores("250m") == 250 and ks.cpu_millicores("2") == 2000
    assert ks.cpu_millicores("123456789n") == pytest.approx(123.456789)
    assert ks.mem_bytes("128Mi") == 128 * 1024 ** 2 and ks.mem_bytes("1Gi") == 1024 ** 3 and ks.mem_bytes("500M") == 5e8


def test_cluster_summary(kubectl):
    s = ks.k8s_cluster_summary(kubectl)
    assert s["context"] == "docker-desktop" and s["server_version"] == "v1.31.4"
    assert s["nodes_ready"] == 1 and s["pods_by_phase"] == {"Running": 3, "Succeeded": 1}
    assert {(w["name"], w["ready"], w["desired"]) for w in s["workloads_not_ready"]} == {("web", 1, 2), ("api", 0, 1)}
    assert s["metrics_available"] is False


def test_node_reservation_without_metrics(kubectl):
    n = ks.k8s_nodes(kubectl)
    node = n["nodes"][0]
    assert node["cpu_requested_percent"] == 5.6 and node["memory_requested_percent"] == 5.7   # finished job excluded
    assert "cpu_used_percent" not in node and "metrics-server" in n["note"]


def test_node_and_pod_usage_with_metrics(kubectl, with_metrics):
    node = ks.k8s_nodes(kubectl)["nodes"][0]
    assert node["cpu_used_percent"] == 15.0 and node["memory_used_percent"] == 85.0
    pods = ks.k8s_pods(kubectl, sort_by="memory")
    assert pods["pods"][0]["name"] == "api-5f6" and pods["pods"][0]["memory_used_mb"] == 400.0
    api = pods["pods"][0]["containers"][0]
    assert api["state"] == "waiting (CrashLoopBackOff)" and api["restarts"] == 7 and api["cpu_limit_m"] == 1000


def test_pods_never_leak_environment(kubectl, with_metrics):
    assert "do-not-leak" not in json.dumps(ks.k8s_pods(kubectl))
    with pytest.raises(ValueError):
        ks.k8s_pods(kubectl, namespace="kube-system; rm -rf /")


def test_namespace_filter(kubectl):
    pods = ks.k8s_pods(kubectl, namespace="kube-system")
    assert [p["name"] for p in pods["pods"]] == ["coredns-abc"]


def test_clear_message_when_kubectl_missing():
    with pytest.raises(ks.K8sUnavailable, match="not installed"):
        ks.k8s_cluster_summary(ks.Kubectl(binary="/nonexistent/kubectl"))


def test_findings_flag_problems(kubectl, with_metrics):
    calls = [{"tool": t, "args": {}, "result": f(kubectl)} for t, f in
             (("k8s_cluster_summary", ks.k8s_cluster_summary), ("k8s_nodes", ks.k8s_nodes), ("k8s_pods", ks.k8s_pods))]
    text = "\n".join(findings_from(calls))
    assert "not ready: deployment default/web has 1 of 2 replicas ready [HIGH]" in text
    assert "memory 85.0% (6.64 GB) [HIGH]" in text
    assert "pod default/api-5f6 on docker-desktop: Running, ready 0/1, 7 restarts" in text
    assert "api (waiting (CrashLoopBackOff), using 300.0m CPU and 400.0 MB" in text


def test_findings_explain_missing_metrics(kubectl):
    text = "\n".join(findings_from([{"tool": "k8s_cluster_summary", "args": {}, "result": ks.k8s_cluster_summary(kubectl)}]))
    assert "metrics-server is not installed" in text


def test_k8s_keyword_plan():
    plan = keyword_plan("Which pods keep restarting in namespace default?", set(), "k8s-usage")
    assert plan[-1] == {"tool": "k8s_pods", "args": {"namespace": "default", "sort_by": "restarts", "limit": 10}}


@pytest.mark.skipif(not LANGGRAPH_AVAILABLE, reason="needs LangGraph")
def test_agent_routes_kubernetes_questions(platform, login):
    reply = send_message(platform["docker_agent"], login("alice"), "How is my Kubernetes cluster doing?")
    d = reply["data"]
    assert d["skill"] == "k8s-usage" and d["framework"] == "langgraph"
    assert {c["tool"] for c in d["tool_calls"]} == {"k8s_cluster_summary", "k8s_nodes", "k8s_pods"}
    assert d["nodes"][0]["name"] == "docker-desktop" and "cluster docker-desktop" in reply["text"]
