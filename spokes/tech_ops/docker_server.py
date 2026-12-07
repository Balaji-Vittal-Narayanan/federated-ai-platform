"""Docker MCP server (read-only): containers and the resources each one uses.

Talks to the Docker Engine API over its local socket (Docker Desktop, Colima,
OrbStack or Rancher Desktop), or DOCKER_HOST if set. It never starts, stops or
changes anything. Data minimisation: container names, images, states and
figures only, never environment variables, commands or labels, which often
hold secrets.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import socket
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from hub.common.http import health

MB, GB = 1024 ** 2, 1024 ** 3

SOCKET_CANDIDATES = [
    "/var/run/docker.sock",
    "~/.docker/run/docker.sock",          # Docker Desktop (newer macOS installs)
    "~/.colima/default/docker.sock",      # Colima
    "~/.orbstack/run/docker.sock",        # OrbStack
    "~/.rd/docker.sock",                  # Rancher Desktop
]

TOOLS = [
    {"name": "docker_info", "description": "Docker engine summary: version, CPUs and memory available, container counts",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_containers", "description": "Containers with name, image, state, status and ports",
     "inputSchema": {"type": "object", "properties": {"include_stopped": {"type": "boolean"}}}},
    {"name": "container_stats", "description": "CPU, memory, network and disk use of each running container",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "inspect_container", "description": "Health, restart count, start time and restart policy of one container",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
]


class DockerUnavailable(Exception):
    pass


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._path)
        self.sock = sock


class DockerClient:
    def __init__(self, host: str | None = None):
        self.host = host or os.environ.get("DOCKER_HOST", "")

    def _connection(self, timeout: float):
        if self.host.startswith("tcp://"):
            u = urlparse(self.host)
            return http.client.HTTPConnection(u.hostname, u.port or 2375, timeout=timeout), self.host
        paths = [self.host[len("unix://"):]] if self.host.startswith("unix://") else SOCKET_CANDIDATES
        for p in paths:
            path = str(Path(p).expanduser())
            if Path(path).exists():
                return _UnixHTTPConnection(path, timeout), path
        raise DockerUnavailable("Docker is not reachable: no Docker socket found. Start Docker Desktop "
                                "(or Colima/OrbStack), or set DOCKER_HOST in .env.")

    def get(self, path: str, timeout: float = 10):
        conn, where = self._connection(timeout)
        try:
            conn.request("GET", path, headers={"Host": "docker"})
            resp = conn.getresponse()
            body = resp.read()
        except (OSError, http.client.HTTPException) as exc:
            raise DockerUnavailable(f"Docker is not reachable at {where}: {exc}. Is Docker running?") from exc
        finally:
            conn.close()
        if resp.status >= 400:
            msg = json.loads(body or b"{}").get("message", f"HTTP {resp.status}") if body else f"HTTP {resp.status}"
            raise ValueError(msg)
        return json.loads(body)


def _r(x, n=1):
    return round(float(x), n)


def _name(c: dict) -> str:
    names = c.get("Names") or [c.get("Id", "")[:12]]
    return names[0].lstrip("/")


def _ports(c: dict) -> list[str]:
    out = []
    for p in c.get("Ports") or []:
        if p.get("PublicPort"):
            out.append(f"{p.get('IP', '')}:{p['PublicPort']}->{p['PrivatePort']}/{p.get('Type', 'tcp')}".lstrip(":"))
    return sorted(set(out))


def docker_info(client: DockerClient):
    i = client.get("/info")
    return {"server_version": i.get("ServerVersion"), "os": i.get("OperatingSystem"), "cpus": i.get("NCPU"),
            "memory_gb": _r((i.get("MemTotal") or 0) / GB), "containers_running": i.get("ContainersRunning", 0),
            "containers_stopped": i.get("ContainersStopped", 0), "containers_paused": i.get("ContainersPaused", 0),
            "images": i.get("Images", 0)}


def list_containers(client: DockerClient, include_stopped: bool = False):
    rows = client.get(f"/containers/json?all={'1' if include_stopped else '0'}")
    return {"containers": [{"id": c.get("Id", "")[:12], "name": _name(c), "image": c.get("Image"),
                            "state": c.get("State"), "status": c.get("Status"), "ports": _ports(c)} for c in rows]}


def _usage(client: DockerClient, c: dict) -> dict:
    s = client.get(f"/containers/{c['Id']}/stats?stream=false", timeout=15)
    cpu, pre = s.get("cpu_stats", {}), s.get("precpu_stats", {})
    cpu_delta = cpu.get("cpu_usage", {}).get("total_usage", 0) - pre.get("cpu_usage", {}).get("total_usage", 0)
    sys_delta = (cpu.get("system_cpu_usage") or 0) - (pre.get("system_cpu_usage") or 0)
    ncpu = cpu.get("online_cpus") or len(cpu.get("cpu_usage", {}).get("percpu_usage") or []) or 1
    cpu_pct = (cpu_delta / sys_delta) * ncpu * 100 if sys_delta > 0 and cpu_delta > 0 else 0.0
    mem = s.get("memory_stats", {})
    stats = mem.get("stats", {})
    used = (mem.get("usage") or 0) - (stats.get("inactive_file") or stats.get("cache") or 0)
    limit = mem.get("limit") or 0
    rx = sum(n.get("rx_bytes", 0) for n in (s.get("networks") or {}).values())
    tx = sum(n.get("tx_bytes", 0) for n in (s.get("networks") or {}).values())
    blk = s.get("blkio_stats", {}).get("io_service_bytes_recursive") or []
    rd = sum(b.get("value", 0) for b in blk if str(b.get("op", "")).lower() == "read")
    wr = sum(b.get("value", 0) for b in blk if str(b.get("op", "")).lower() == "write")
    return {"name": _name(c), "image": c.get("Image"), "cpu_percent": _r(cpu_pct), "memory_mb": _r(max(used, 0) / MB),
            "memory_limit_mb": _r(limit / MB), "memory_percent": _r(used / limit * 100) if limit else None,
            "net_rx_mb": _r(rx / MB, 2), "net_tx_mb": _r(tx / MB, 2), "block_read_mb": _r(rd / MB, 2),
            "block_write_mb": _r(wr / MB, 2), "pids": (s.get("pids_stats") or {}).get("current")}


def container_stats(client: DockerClient):
    running = client.get("/containers/json?all=0")
    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(lambda c: _usage(client, c), running))
    rows.sort(key=lambda r: (r["cpu_percent"], r["memory_mb"]), reverse=True)
    return {"containers": rows, "running": len(rows),
            "total_cpu_percent": _r(sum(r["cpu_percent"] for r in rows)),
            "total_memory_mb": _r(sum(r["memory_mb"] for r in rows)),
            "note": "cpu_percent is per core: 100 means one full core"}


_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def inspect_container(client: DockerClient, name: str):
    if not _SAFE_NAME.match(name or ""):
        raise ValueError("container name may contain only letters, digits, '.', '_' and '-'")
    i = client.get(f"/containers/{name}/json")
    st = i.get("State", {})
    return {"name": i.get("Name", "").lstrip("/"), "image": i.get("Config", {}).get("Image"),
            "state": st.get("Status"), "health": (st.get("Health") or {}).get("Status", "no healthcheck"),
            "restart_count": i.get("RestartCount", 0), "started_at": st.get("StartedAt"),
            "exit_code": st.get("ExitCode"), "oom_killed": st.get("OOMKilled"),
            "restart_policy": (i.get("HostConfig", {}).get("RestartPolicy") or {}).get("Name") or "no"}


def create_app(client: DockerClient | None = None) -> Starlette:
    docker = client or DockerClient()
    handlers = {"docker_info": docker_info, "list_containers": list_containers,
                "container_stats": container_stats, "inspect_container": inspect_container}

    async def mcp(request):
        rpc = await request.json()
        rid, method = rpc.get("id"), rpc.get("method")
        if method == "initialize":
            return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "docker-mcp", "version": "0.1.0"}}})
        if method == "tools/list":
            return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        if method == "tools/call":
            params = rpc.get("params", {})
            fn = handlers.get(params.get("name"))
            if fn is None:
                return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "unknown tool"}})
            try:
                out = await run_in_threadpool(fn, docker, **params.get("arguments", {}))
            except (DockerUnavailable, ValueError, TypeError) as exc:
                return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": str(exc)}})
            return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": json.dumps(out)}], "structuredContent": out}})
        return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}})

    return Starlette(routes=[Route("/health", health), Route("/mcp", mcp, methods=["POST"])])
