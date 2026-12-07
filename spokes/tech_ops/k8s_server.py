"""Kubernetes MCP server (read-only): cluster, nodes, pods, containers and workloads.

Uses `kubectl` with your kubeconfig (Docker Desktop's built-in Kubernetes sets up
the `docker-desktop` context). Only fixed `kubectl get` commands built here are
run; no user text is passed to the shell. Secrets and ConfigMaps are never read,
and pod specs are reduced to names, images, states and resource figures.

Live CPU/memory usage comes from metrics-server (`metrics.k8s.io`). Without it,
the tools still report what pods have reserved (requests and limits).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from hub.common.http import health

MI = 1024 ** 2
METRICS_HINT = ("Live usage needs metrics-server. Install it with: kubectl apply -f "
                "https://github.com/kubernetes-sigs/metrics-server/releases/latest/download/components.yaml ; "
                "on Docker Desktop also run: kubectl patch deployment metrics-server -n kube-system --type=json "
                "-p '[{\"op\":\"add\",\"path\":\"/spec/template/spec/containers/0/args/-\",\"value\":\"--kubelet-insecure-tls\"}]'")

TOOLS = [
    {"name": "k8s_cluster_summary", "description": "Context, version, node/namespace counts, pods by phase, workloads not ready",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "k8s_nodes", "description": "Each node: status, capacity, CPU/memory reserved by pods and live usage",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "k8s_pods", "description": "Pods and their containers: state, restarts, requests/limits and live usage",
     "inputSchema": {"type": "object", "properties": {"namespace": {"type": "string"},
                                                      "sort_by": {"type": "string", "enum": ["cpu", "memory", "restarts"]},
                                                      "limit": {"type": "integer"}}}},
]


class K8sUnavailable(Exception):
    pass


# ---------- quantities ----------
_CPU = {"n": 1e-6, "u": 1e-3, "m": 1.0, "": 1000.0}
_MEM = {"Ki": 1024, "Mi": 1024 ** 2, "Gi": 1024 ** 3, "Ti": 1024 ** 4, "K": 1e3, "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "": 1}


def cpu_millicores(q) -> float:
    if q in (None, ""):
        return 0.0
    m = re.fullmatch(r"([0-9.]+(?:e[0-9]+)?)([numk]?)", str(q))
    if not m:
        return 0.0
    val, unit = float(m.group(1)), m.group(2)
    return val * 1e6 if unit == "k" else val * _CPU[unit]


def mem_bytes(q) -> float:
    if q in (None, ""):
        return 0.0
    m = re.fullmatch(r"([0-9.]+(?:e[0-9]+)?)(Ki|Mi|Gi|Ti|K|k|M|G|T)?", str(q))
    return float(m.group(1)) * _MEM[m.group(2) or ""] if m else 0.0


def _r(x, n=1):
    return round(float(x), n)


def _pct(part, whole):
    return _r(part / whole * 100) if whole else None


# ---------- kubectl ----------
class Kubectl:
    def __init__(self, binary: str | None = None, context: str | None = None):
        self.binary = binary or os.environ.get("KUBECTL", "kubectl")
        self.context = context if context is not None else os.environ.get("KUBE_CONTEXT", "")

    def _run(self, *args: str) -> str:
        exe = shutil.which(self.binary) or (self.binary if os.path.exists(self.binary) else None)
        if not exe:
            raise K8sUnavailable("kubectl is not installed or not on PATH. Docker Desktop installs it when you "
                                 "enable Kubernetes (Settings > Kubernetes > Enable Kubernetes).")
        prefix = [sys.executable, exe] if exe.endswith(".py") else [exe]     # test stand-in is a Python script
        cmd = prefix + (["--context", self.context] if self.context else []) + list(args) + ["--request-timeout=10s"]
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
        except subprocess.TimeoutExpired as exc:
            raise K8sUnavailable("the Kubernetes API did not answer within 20 seconds") from exc
        if out.returncode != 0:
            err = (out.stderr or out.stdout).strip().splitlines()
            raise K8sUnavailable("kubectl failed: " + (err[-1] if err else f"exit {out.returncode}")
                                 + ". Is Kubernetes enabled and running in Docker Desktop?")
        return out.stdout

    def get(self, resource: str, all_namespaces: bool = False, namespace: str | None = None) -> list[dict]:
        args = ["get", resource, "-o", "json"]
        if namespace:
            args += ["-n", namespace]
        elif all_namespaces:
            args.append("-A")
        return json.loads(self._run(*args)).get("items", [])

    def raw(self, path: str) -> dict:
        return json.loads(self._run("get", "--raw", path))

    def current_context(self) -> str:
        return self.context or self._run("config", "current-context").strip()

    def server_version(self) -> str | None:
        try:
            return json.loads(self._run("version", "-o", "json")).get("serverVersion", {}).get("gitVersion")
        except (K8sUnavailable, ValueError):
            return None


def _metrics(k: Kubectl, kind: str):
    """Live usage from metrics-server, or None when it isn't installed."""
    try:
        return k.raw(f"/apis/metrics.k8s.io/v1beta1/{kind}").get("items", [])
    except (K8sUnavailable, ValueError):
        return None


def _active(pod: dict) -> bool:
    return pod.get("status", {}).get("phase") not in ("Succeeded", "Failed")


def _reserved(pod: dict) -> tuple[float, float, float, float]:
    rc = rm = lc = lm = 0.0
    for c in pod.get("spec", {}).get("containers", []):
        res = c.get("resources", {})
        rc += cpu_millicores(res.get("requests", {}).get("cpu"))
        rm += mem_bytes(res.get("requests", {}).get("memory"))
        lc += cpu_millicores(res.get("limits", {}).get("cpu"))
        lm += mem_bytes(res.get("limits", {}).get("memory"))
    return rc, rm, lc, lm


def _age(ts: str | None) -> str | None:
    if not ts:
        return None
    delta = datetime.now(timezone.utc) - datetime.fromisoformat(ts.replace("Z", "+00:00"))
    h = delta.total_seconds() / 3600
    return f"{_r(h / 24)}d" if h >= 48 else f"{_r(h)}h"


# ---------- tools ----------
def k8s_cluster_summary(k: Kubectl):
    nodes, pods, nss = k.get("nodes"), k.get("pods", all_namespaces=True), k.get("namespaces")
    phases: dict[str, int] = {}
    for p in pods:
        ph = p.get("status", {}).get("phase", "Unknown")
        phases[ph] = phases.get(ph, 0) + 1
    not_ready = []
    for kind in ("deployments", "statefulsets", "daemonsets"):
        for w in k.get(kind, all_namespaces=True):
            st, meta = w.get("status", {}), w.get("metadata", {})
            want = st.get("desiredNumberScheduled") if kind == "daemonsets" else w.get("spec", {}).get("replicas", 1)
            ready = st.get("numberReady") if kind == "daemonsets" else st.get("readyReplicas", 0)
            if (ready or 0) < (want or 0):
                not_ready.append({"kind": kind[:-1], "namespace": meta.get("namespace"), "name": meta.get("name"),
                                  "ready": ready or 0, "desired": want})
    restarts = sum(cs.get("restartCount", 0) for p in pods for cs in p.get("status", {}).get("containerStatuses") or [])
    return {"context": k.current_context(), "server_version": k.server_version(), "nodes": len(nodes),
            "nodes_ready": sum(1 for n in nodes if _node_ready(n)), "namespaces": len(nss), "pods": len(pods),
            "pods_by_phase": phases, "container_restarts_total": restarts, "workloads_not_ready": not_ready,
            "metrics_available": _metrics(k, "nodes") is not None}


def _node_ready(n: dict) -> bool:
    return any(c.get("type") == "Ready" and c.get("status") == "True" for c in n.get("status", {}).get("conditions", []))


def k8s_nodes(k: Kubectl):
    nodes, pods = k.get("nodes"), [p for p in k.get("pods", all_namespaces=True) if _active(p)]
    usage = {m["metadata"]["name"]: m.get("usage", {}) for m in (_metrics(k, "nodes") or [])}
    out = []
    for n in nodes:
        name, st = n["metadata"]["name"], n.get("status", {})
        alloc, cap, info = st.get("allocatable", {}), st.get("capacity", {}), st.get("nodeInfo", {})
        a_cpu, a_mem = cpu_millicores(alloc.get("cpu")), mem_bytes(alloc.get("memory"))
        on_node = [p for p in pods if p.get("spec", {}).get("nodeName") == name]
        rc = rm = lc = lm = 0.0
        for p in on_node:
            a, b, c, d = _reserved(p)
            rc, rm, lc, lm = rc + a, rm + b, lc + c, lm + d
        roles = [l.split("/", 1)[1] for l in n["metadata"].get("labels", {}) if l.startswith("node-role.kubernetes.io/")]
        row = {"name": name, "ready": _node_ready(n), "roles": roles or ["worker"],
               "kubelet_version": info.get("kubeletVersion"), "os_arch": f"{info.get('osImage')} {info.get('architecture')}",
               "cpu_allocatable_cores": _r(a_cpu / 1000, 2), "memory_allocatable_gb": _r(a_mem / 1024 ** 3, 2),
               "pods": len(on_node), "pods_capacity": int(cap.get("pods", 0) or 0),
               "cpu_requested_percent": _pct(rc, a_cpu), "memory_requested_percent": _pct(rm, a_mem),
               "cpu_limits_percent": _pct(lc, a_cpu), "memory_limits_percent": _pct(lm, a_mem)}
        if name in usage:
            u_cpu, u_mem = cpu_millicores(usage[name].get("cpu")), mem_bytes(usage[name].get("memory"))
            row.update({"cpu_used_cores": _r(u_cpu / 1000, 2), "cpu_used_percent": _pct(u_cpu, a_cpu),
                        "memory_used_gb": _r(u_mem / 1024 ** 3, 2), "memory_used_percent": _pct(u_mem, a_mem)})
        out.append(row)
    result = {"nodes": out, "metrics_available": bool(usage)}
    if not usage:
        result["note"] = METRICS_HINT
    return result


_NS = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")


def k8s_pods(k: Kubectl, namespace: str | None = None, sort_by: str = "cpu", limit: int = 15):
    if namespace and not _NS.match(namespace):
        raise ValueError("namespace must be a valid Kubernetes name")
    pods = k.get("pods", namespace=namespace, all_namespaces=not namespace)
    metrics = _metrics(k, f"namespaces/{namespace}/pods" if namespace else "pods")
    usage = {}
    for m in metrics or []:
        key = (m["metadata"].get("namespace"), m["metadata"]["name"])
        usage[key] = {c["name"]: (cpu_millicores(c["usage"].get("cpu")), mem_bytes(c["usage"].get("memory")))
                      for c in m.get("containers", [])}
    rows = []
    for p in pods:
        meta, st = p["metadata"], p.get("status", {})
        statuses = {cs["name"]: cs for cs in st.get("containerStatuses") or []}
        pu = usage.get((meta.get("namespace"), meta["name"]), {})
        containers = []
        for c in p.get("spec", {}).get("containers", []):
            cs, res = statuses.get(c["name"], {}), c.get("resources", {})
            state = next(iter(cs.get("state", {}) or {"unknown": {}}))
            reason = (cs.get("state", {}).get(state) or {}).get("reason")
            u = pu.get(c["name"])
            containers.append({
                "name": c["name"], "image": c.get("image"), "ready": cs.get("ready", False),
                "state": state + (f" ({reason})" if reason else ""), "restarts": cs.get("restartCount", 0),
                "cpu_request_m": _r(cpu_millicores(res.get("requests", {}).get("cpu")), 0),
                "cpu_limit_m": _r(cpu_millicores(res.get("limits", {}).get("cpu")), 0),
                "memory_request_mb": _r(mem_bytes(res.get("requests", {}).get("memory")) / MI),
                "memory_limit_mb": _r(mem_bytes(res.get("limits", {}).get("memory")) / MI),
                "cpu_used_m": _r(u[0], 0) if u else None, "memory_used_mb": _r(u[1] / MI) if u else None})
        cpu_used = sum(c["cpu_used_m"] or 0 for c in containers)
        mem_used = sum(c["memory_used_mb"] or 0 for c in containers)
        rows.append({"namespace": meta.get("namespace"), "name": meta["name"], "node": p.get("spec", {}).get("nodeName"),
                     "phase": st.get("phase"), "ready": f"{sum(c['ready'] for c in containers)}/{len(containers)}",
                     "restarts": sum(c["restarts"] for c in containers), "age": _age(meta.get("creationTimestamp")),
                     "cpu_used_m": _r(cpu_used, 0) if pu else None, "memory_used_mb": _r(mem_used) if pu else None,
                     "containers": containers})
    key = {"memory": lambda r: r["memory_used_mb"] or 0, "restarts": lambda r: r["restarts"]}.get(
        sort_by, lambda r: r["cpu_used_m"] or 0)
    rows.sort(key=lambda r: (key(r), r["restarts"]), reverse=True)
    out = {"pods": rows[:max(1, min(int(limit), 50))], "total_pods": len(rows), "metrics_available": metrics is not None}
    if metrics is None:
        out["note"] = METRICS_HINT
    return out


def create_app(kubectl: Kubectl | None = None) -> Starlette:
    k = kubectl or Kubectl()
    handlers = {"k8s_cluster_summary": k8s_cluster_summary, "k8s_nodes": k8s_nodes, "k8s_pods": k8s_pods}

    async def mcp(request):
        rpc = await request.json()
        rid, method = rpc.get("id"), rpc.get("method")
        if method == "initialize":
            return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "k8s-mcp", "version": "0.1.0"}}})
        if method == "tools/list":
            return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        if method == "tools/call":
            params = rpc.get("params", {})
            fn = handlers.get(params.get("name"))
            if fn is None:
                return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "unknown tool"}})
            try:
                out = await run_in_threadpool(fn, k, **params.get("arguments", {}))
            except (K8sUnavailable, ValueError, TypeError) as exc:
                return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": str(exc)}})
            return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": json.dumps(out)}], "structuredContent": out}})
        return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}})

    return Starlette(routes=[Route("/health", health), Route("/mcp", mcp, methods=["POST"])])
