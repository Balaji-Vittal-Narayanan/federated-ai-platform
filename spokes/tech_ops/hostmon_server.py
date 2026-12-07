"""Host monitoring MCP server: live CPU, memory, disk, network, processes and local-LLM usage.

Reads the machine it runs on (your Mac under `make run`; the container under Docker).
Data minimisation: process names and resource figures only, never command lines,
usernames or file paths, because those can contain secrets.
"""
from __future__ import annotations

import json
import os
import time

import psutil
import requests
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from hub.common.http import health

GB, MB = 1024 ** 3, 1024 ** 2

TOOLS = [
    {"name": "get_system_summary", "description": "CPU, memory, swap, load and uptime",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_disk_usage", "description": "Volume usage and disk read/write rate",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_network_usage", "description": "Per-interface send/receive rate and totals",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_top_processes", "description": "Processes using the most CPU or memory (names and figures only)",
     "inputSchema": {"type": "object", "properties": {"sort_by": {"type": "string", "enum": ["cpu", "memory"]},
                                                      "limit": {"type": "integer"}}}},
    {"name": "get_llm_usage", "description": "CPU and memory used by local LLM runtimes and their loaded models",
     "inputSchema": {"type": "object", "properties": {}}},
]

# Process-name patterns for local LLM runtimes (lower-case substrings).
RUNTIMES = {
    "Ollama": ("ollama",),
    "LM Studio": ("lm studio", "lmstudio", "lms", "llmworker"),
    "llama.cpp / MLX": ("llama-server", "llama-cli", "mlx_lm", "mlx-lm"),
}


def _r(x, n=1):
    return round(float(x), n)


def system_summary():
    per_core = psutil.cpu_percent(interval=0.5, percpu=True)     # one sample for both figures
    cpu = sum(per_core) / len(per_core) if per_core else psutil.cpu_percent(interval=0.5)
    vm, sw = psutil.virtual_memory(), psutil.swap_memory()
    try:
        load = [_r(x, 2) for x in os.getloadavg()]
    except OSError:
        load = None
    return {
        "cpu": {"percent": _r(cpu), "busiest_core_percent": _r(max(per_core) if per_core else cpu),
                "cores_logical": psutil.cpu_count(), "cores_physical": psutil.cpu_count(logical=False),
                "load_average_1_5_15m": load},
        "memory": {"total_gb": _r(vm.total / GB), "used_gb": _r((vm.total - vm.available) / GB),
                   "available_gb": _r(vm.available / GB), "percent": _r(vm.percent),
                   "swap_used_gb": _r(sw.used / GB), "swap_percent": _r(sw.percent)},
        "uptime_hours": _r((time.time() - psutil.boot_time()) / 3600),
    }


def disk_usage():
    vols, seen = [], set()
    for part in psutil.disk_partitions(all=False):
        if part.mountpoint in seen or part.fstype in ("devfs", "autofs", "squashfs", "tmpfs", "overlay"):
            continue
        if part.mountpoint.startswith(("/System/Volumes/", "/private/var/vm", "/snap/", "/boot")) \
                and part.mountpoint != "/System/Volumes/Data":
            continue
        try:
            u = psutil.disk_usage(part.mountpoint)
        except (PermissionError, OSError):
            continue
        if u.total < 1 * GB:              # skip tiny utility mounts (installer images, tool mounts)
            continue
        seen.add(part.mountpoint)
        vols.append({"mount": part.mountpoint, "total_gb": _r(u.total / GB), "used_gb": _r(u.used / GB),
                     "free_gb": _r(u.free / GB), "percent": _r(u.percent)})
    io1 = psutil.disk_io_counters()
    time.sleep(1)
    io2 = psutil.disk_io_counters()
    io = None
    if io1 and io2:
        io = {"read_mb_s": _r((io2.read_bytes - io1.read_bytes) / MB),
              "write_mb_s": _r((io2.write_bytes - io1.write_bytes) / MB)}
    return {"volumes": vols[:6], "io": io}


def network_usage():
    a = psutil.net_io_counters(pernic=True)
    time.sleep(1)
    b = psutil.net_io_counters(pernic=True)
    stats = psutil.net_if_stats()
    out = []
    for name, nb in b.items():
        na = a.get(name)
        if not na or not stats.get(name, None) or not stats[name].isup or name.startswith(("lo", "utun", "awdl", "llw", "anpi", "bridge", "gif", "stf", "ap")):
            continue
        out.append({"interface": name, "sent_kb_s": _r((nb.bytes_sent - na.bytes_sent) / 1024),
                    "recv_kb_s": _r((nb.bytes_recv - na.bytes_recv) / 1024),
                    "total_sent_gb": _r(nb.bytes_sent / GB, 2), "total_recv_gb": _r(nb.bytes_recv / GB, 2)})
    out.sort(key=lambda x: x["sent_kb_s"] + x["recv_kb_s"], reverse=True)
    return {"interfaces": out[:5]}


def _sample_processes(window: float = 0.5) -> list[dict]:
    procs = []
    for p in psutil.process_iter(["pid", "name"]):
        try:
            p.cpu_percent(None)
            procs.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    time.sleep(window)
    total_mem = psutil.virtual_memory().total
    rows = []
    for p in procs:
        try:
            with p.oneshot():
                rss = p.memory_info().rss
                rows.append({"pid": p.pid, "name": p.info["name"] or "?", "cpu_percent": _r(p.cpu_percent(None)),
                             "memory_mb": _r(rss / MB), "memory_percent": _r(rss / total_mem * 100),
                             "threads": p.num_threads()})
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return rows


def top_processes(sort_by: str = "cpu", limit: int = 8):
    key = "memory_mb" if sort_by == "memory" else "cpu_percent"
    rows = _sample_processes()
    rows.sort(key=lambda r: r[key], reverse=True)
    return {"sort_by": "memory" if key == "memory_mb" else "cpu", "process_count": len(rows),
            "note": "cpu_percent is per core: 100 means one full core", "processes": rows[:max(1, min(int(limit), 25))]}


def _runtime_of(name: str) -> str | None:
    n = name.lower()
    for runtime, pats in RUNTIMES.items():
        if any(n == pat or (len(pat) > 3 and pat in n) for pat in pats):
            return runtime
    return None


def llm_usage():
    rows = _sample_processes()
    total_mem = psutil.virtual_memory().total
    runtimes = {}
    for r in rows:
        rt = _runtime_of(r["name"])
        if not rt:
            continue
        agg = runtimes.setdefault(rt, {"runtime": rt, "processes": 0, "cpu_percent": 0.0, "memory_mb": 0.0,
                                       "process_names": set()})
        agg["processes"] += 1
        agg["cpu_percent"] += r["cpu_percent"]
        agg["memory_mb"] += r["memory_mb"]
        agg["process_names"].add(r["name"])
    out = []
    for name in RUNTIMES:
        agg = runtimes.get(name)
        if agg:
            out.append({"runtime": name, "running": True, "processes": agg["processes"],
                        "cpu_percent": _r(agg["cpu_percent"]), "memory_gb": _r(agg["memory_mb"] / 1024, 2),
                        "share_of_total_memory_percent": _r(agg["memory_mb"] * MB / total_mem * 100),
                        "process_names": sorted(agg["process_names"])[:5]})
        else:
            out.append({"runtime": name, "running": False})

    ollama_models, lms_models = [], []
    base = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
    try:
        for m in requests.get(f"{base}/api/ps", timeout=2).json().get("models", []):
            ollama_models.append({"model": m.get("name"), "size_gb": _r(m.get("size", 0) / GB, 2),
                                  "in_gpu_memory_gb": _r(m.get("size_vram", 0) / GB, 2),
                                  "unloads_at": m.get("expires_at")})
    except (requests.RequestException, ValueError):
        pass
    lms = os.environ.get("LMSTUDIO_URL", "http://127.0.0.1:1234/v1").rstrip("/")
    lms_root = lms[:-3] if lms.endswith("/v1") else lms
    try:
        for m in requests.get(f"{lms_root}/api/v0/models", timeout=2).json().get("data", []):
            if m.get("state") == "loaded":
                lms_models.append({"model": m.get("id"), "type": m.get("type"),
                                   "quantization": m.get("quantization"), "max_context": m.get("max_context_length")})
    except (requests.RequestException, ValueError):
        pass
    used = sum(r.get("memory_gb", 0) for r in out)
    return {"runtimes": out, "ollama_loaded_models": ollama_models, "lmstudio_loaded_models": lms_models,
            "llm_memory_total_gb": _r(used, 2),
            "llm_share_of_total_memory_percent": _r(used * GB / total_mem * 100),
            "total_memory_gb": _r(total_mem / GB),
            "note": ("On Apple silicon, model weights live in unified memory; a model's size in Ollama is a better "
                     "guide to its footprint than process memory alone.")}


def create_app() -> Starlette:
    handlers = {"get_system_summary": system_summary, "get_disk_usage": disk_usage,
                "get_network_usage": network_usage, "get_top_processes": top_processes, "get_llm_usage": llm_usage}

    async def mcp(request):
        rpc = await request.json()
        rid, method = rpc.get("id"), rpc.get("method")
        if method == "initialize":
            return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "hostmon-mcp", "version": "0.1.0"}}})
        if method == "tools/list":
            return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        if method == "tools/call":
            params = rpc.get("params", {})
            fn = handlers.get(params.get("name"))
            if fn is None:
                return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "unknown tool"}})
            try:
                out = await run_in_threadpool(fn, **params.get("arguments", {}))
            except (TypeError, ValueError, psutil.Error) as exc:
                return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": str(exc)}})
            return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": json.dumps(out)}], "structuredContent": out}})
        return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}})

    return Starlette(routes=[Route("/health", health), Route("/mcp", mcp, methods=["POST"])])
