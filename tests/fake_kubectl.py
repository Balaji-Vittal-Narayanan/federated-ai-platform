#!/usr/bin/env python3
"""A stand-in `kubectl` for tests: a one-node Docker Desktop cluster. FAKE_K8S_METRICS=1 adds metrics-server."""
import json
import os
import sys

args = [a for a in sys.argv[1:] if not a.startswith("--request-timeout")]
if args[:1] == ["--context"]:
    args = args[2:]


def res(rc, rm, lc=None, lm=None):
    r = {"requests": {"cpu": rc, "memory": rm}}
    if lc or lm:
        r["limits"] = {k: v for k, v in (("cpu", lc), ("memory", lm)) if v}
    return r


def pod(ns, name, phase, containers, statuses):
    return {"metadata": {"namespace": ns, "name": name, "creationTimestamp": "2026-11-30T00:00:00Z"},
            "spec": {"nodeName": "docker-desktop", "containers": containers},
            "status": {"phase": phase, "containerStatuses": statuses}}


PODS = [
    pod("default", "web-7d9", "Running",
        [{"name": "nginx", "image": "nginx:1.27", "resources": res("100m", "128Mi", "500m", "256Mi"),
          "env": [{"name": "API_TOKEN", "value": "do-not-leak"}]}],
        [{"name": "nginx", "ready": True, "restartCount": 0, "state": {"running": {}}}]),
    pod("default", "api-5f6", "Running",
        [{"name": "api", "image": "myorg/api:2.1", "resources": res("250m", "256Mi", "1", "512Mi")}],
        [{"name": "api", "ready": False, "restartCount": 7, "state": {"waiting": {"reason": "CrashLoopBackOff"}}}]),
    pod("kube-system", "coredns-abc", "Running",
        [{"name": "coredns", "image": "coredns:1.11", "resources": res("100m", "70Mi", None, "170Mi")}],
        [{"name": "coredns", "ready": True, "restartCount": 0, "state": {"running": {}}}]),
    pod("default", "job-done", "Succeeded",
        [{"name": "job", "image": "busybox", "resources": res("2", "4Gi")}],
        [{"name": "job", "ready": False, "restartCount": 0, "state": {"terminated": {"reason": "Completed"}}}]),
]
NODE = {"metadata": {"name": "docker-desktop", "labels": {"node-role.kubernetes.io/control-plane": ""}},
        "status": {"allocatable": {"cpu": "8", "memory": "8000Mi", "pods": "110"},
                   "capacity": {"cpu": "8", "memory": "8100Mi", "pods": "110"},
                   "conditions": [{"type": "Ready", "status": "True"}],
                   "nodeInfo": {"kubeletVersion": "v1.31.4", "osImage": "Docker Desktop", "architecture": "arm64"}}}
WORKLOADS = {
    "deployments": [
        {"metadata": {"namespace": "default", "name": "web"}, "spec": {"replicas": 2}, "status": {"readyReplicas": 1}},
        {"metadata": {"namespace": "default", "name": "api"}, "spec": {"replicas": 1}, "status": {}},
        {"metadata": {"namespace": "kube-system", "name": "coredns"}, "spec": {"replicas": 1}, "status": {"readyReplicas": 1}}],
    "statefulsets": [],
    "daemonsets": [{"metadata": {"namespace": "kube-system", "name": "kube-proxy"},
                    "status": {"desiredNumberScheduled": 1, "numberReady": 1}}],
}
METRICS = os.environ.get("FAKE_K8S_METRICS") == "1"


def out(obj):
    print(json.dumps(obj))
    sys.exit(0)


if args[:2] == ["config", "current-context"]:
    print("docker-desktop"); sys.exit(0)
if args[:1] == ["version"]:
    out({"serverVersion": {"gitVersion": "v1.31.4"}})
if args[:2] == ["get", "--raw"]:
    if not METRICS:
        print("Error from server (NotFound): the server could not find the requested resource", file=sys.stderr)
        sys.exit(1)
    if args[2].endswith("/nodes"):
        out({"items": [{"metadata": {"name": "docker-desktop"}, "usage": {"cpu": "1200m", "memory": "6800Mi"}}]})
    usage = {"web-7d9": ("5m", "20Mi"), "api-5f6": ("300m", "400Mi"), "coredns-abc": ("3m", "15Mi")}
    out({"items": [{"metadata": {"namespace": p["metadata"]["namespace"], "name": p["metadata"]["name"]},
                    "containers": [{"name": p["spec"]["containers"][0]["name"],
                                    "usage": {"cpu": usage[p["metadata"]["name"]][0], "memory": usage[p["metadata"]["name"]][1]}}]}
                   for p in PODS if p["metadata"]["name"] in usage]})
if args[:1] == ["get"]:
    kind = args[1]
    ns = args[args.index("-n") + 1] if "-n" in args else None
    if kind == "nodes":
        out({"items": [NODE]})
    if kind == "namespaces":
        out({"items": [{"metadata": {"name": n}} for n in ("default", "kube-system", "kube-public")]})
    if kind == "pods":
        out({"items": [p for p in PODS if not ns or p["metadata"]["namespace"] == ns]})
    if kind in WORKLOADS:
        out({"items": WORKLOADS[kind]})
print(f"error: unsupported fake command {args}", file=sys.stderr)
sys.exit(1)
