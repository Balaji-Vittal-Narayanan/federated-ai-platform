"""Start one service (containers) or all services (laptop).

    python -m hub.services all              # whole platform in one process
    python -m hub.services gateway          # one service, e.g. inside a container
"""
from __future__ import annotations

import argparse
import os
import signal
import threading
from urllib.parse import urlparse

import uvicorn

from hub.common.config import DEFAULT_PORTS, service_url
from hub.common.http import configure_logging


def factories() -> dict:
    from hub.gateway.app import create_app as gateway
    from hub.identity.app import create_app as idp
    from hub.rag.app import create_app as rag
    from hub.registry.app import create_app as registry
    from spokes.tech_ops.incident_agent import create_app as techops_agent
    from spokes.tech_ops.mcp_server import create_app as techops_mcp
    from spokes.clients.policy_agent import create_app as clients_agent
    from spokes.fincrime.mcp_server import create_app as fincrime_mcp
    from spokes.fincrime.triage_agent import create_app as fincrime_agent
    from hub.console.app import create_app as console
    from spokes.tech_ops.hostmon_server import create_app as hostmon_mcp
    from spokes.tech_ops.host_agent import create_app as hostmon_agent
    from spokes.tech_ops.docker_server import create_app as docker_mcp
    from spokes.tech_ops.docker_agent import create_app as docker_agent
    from spokes.tech_ops.k8s_server import create_app as k8s_mcp

    # Order matters only for readiness: dependencies first.
    return {"idp": idp, "techops_mcp": techops_mcp, "gateway": gateway, "rag": rag,
            "registry": registry, "techops_agent": techops_agent, "clients_agent": clients_agent,
            "fincrime_mcp": fincrime_mcp, "fincrime_agent": fincrime_agent,
            "hostmon_mcp": hostmon_mcp, "hostmon_agent": hostmon_agent,
            "docker_mcp": docker_mcp, "k8s_mcp": k8s_mcp, "docker_agent": docker_agent, "console": console}


def port_of(name: str) -> int:
    return urlparse(service_url(name)).port or DEFAULT_PORTS[name]


def start_all(host: str = "127.0.0.1"):
    from hub.common.runner import ServiceGroup

    group = ServiceGroup()
    for name, factory in factories().items():
        group.start(name, factory(), port_of(name), host)
    return group


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("service", choices=["all", *DEFAULT_PORTS])
    parser.add_argument("--host", default=os.environ.get("BIND_HOST", "127.0.0.1"))
    args = parser.parse_args()
    configure_logging()
    if args.service == "all":
        group = start_all(args.host)
        for name in factories():
            print(f"  {name:14s} {service_url(name)}")
        print(f"\nOpen the console: {service_url('console')}\nPlatform running. Ctrl+C to stop.")
        stop = threading.Event()
        signal.signal(signal.SIGINT, lambda *_: stop.set())
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        stop.wait()
        group.stop()
    else:
        uvicorn.run(factories()[args.service](), host=args.host, port=port_of(args.service), log_level="info")


if __name__ == "__main__":
    main()
