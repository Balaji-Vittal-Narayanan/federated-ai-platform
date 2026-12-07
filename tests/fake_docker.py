"""A stand-in Docker Engine API served on a unix socket, like Docker Desktop's."""
import threading
import time
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

MB = 1024 ** 2
CONTAINERS = [
    {"Id": "a1" * 32, "Names": ["/postgres-db"], "Image": "postgres:16", "State": "running", "Status": "Up 2 hours",
     "Ports": [{"IP": "0.0.0.0", "PrivatePort": 5432, "PublicPort": 5432, "Type": "tcp"}]},
    {"Id": "b2" * 32, "Names": ["/redis-cache"], "Image": "redis:7", "State": "running", "Status": "Up 2 hours",
     "Ports": []},
]
STOPPED = [{"Id": "c3" * 32, "Names": ["/old-job"], "Image": "busybox", "State": "exited",
            "Status": "Exited (0) 3 days ago", "Ports": []}]
USAGE = {"a1" * 32: (9_000_000, 900 * MB, 1024 * MB), "b2" * 32: (1_000_000, 40 * MB, 512 * MB)}


async def info(_r):
    return JSONResponse({"ServerVersion": "27.3.1", "OperatingSystem": "Docker Desktop", "NCPU": 8,
                         "MemTotal": 8 * 1024 ** 3, "ContainersRunning": 2, "ContainersStopped": 1,
                         "ContainersPaused": 0, "Images": 5})


async def containers(request):
    return JSONResponse(CONTAINERS + (STOPPED if request.query_params.get("all") == "1" else []))


async def stats(request):
    cpu, used, limit = USAGE[request.path_params["cid"]]
    return JSONResponse({
        "cpu_stats": {"cpu_usage": {"total_usage": 10_000_000 + cpu}, "system_cpu_usage": 1_100_000_000, "online_cpus": 8},
        "precpu_stats": {"cpu_usage": {"total_usage": 10_000_000}, "system_cpu_usage": 1_000_000_000},
        "memory_stats": {"usage": used + 10 * MB, "limit": limit, "stats": {"inactive_file": 10 * MB}},
        "networks": {"eth0": {"rx_bytes": 5 * MB, "tx_bytes": 2 * MB}},
        "blkio_stats": {"io_service_bytes_recursive": [{"op": "read", "value": 3 * MB}, {"op": "write", "value": 1 * MB}]},
        "pids_stats": {"current": 12}})


async def inspect(request):
    name = request.path_params["name"]
    if name not in ("postgres-db", "redis-cache"):
        return JSONResponse({"message": f"No such container: {name}"}, status_code=404)
    return JSONResponse({"Name": "/" + name, "Config": {"Image": "postgres:16", "Env": ["POSTGRES_PASSWORD=secret"]},
                         "State": {"Status": "running", "StartedAt": "2026-12-01T01:00:00Z", "ExitCode": 0,
                                   "OOMKilled": False, "Health": {"Status": "healthy"}},
                         "RestartCount": 2, "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}}})


def start(socket_path: str):
    app = Starlette(routes=[Route("/info", info), Route("/containers/json", containers),
                            Route("/containers/{cid}/stats", stats), Route("/containers/{name}/json", inspect)])
    server = uvicorn.Server(uvicorn.Config(app, uds=socket_path, log_level="warning", lifespan="off"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if Path(socket_path).exists():
            break
        time.sleep(0.05)
    return server
