"""Registry: what tools (MCP) and agents (A2A) exist, who owns them, and whether they're up.

GET /v1/tools    governed tool registry, merged with each MCP server's live tools/list
GET /v1/agents   agent cards fetched from each agent's /.well-known/agent.json
"""
from __future__ import annotations

import requests
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from hub.common.config import load_platform_config
from hub.common.http import health


def create_app() -> Starlette:
    cfg = load_platform_config()

    async def tools(_request):
        out = []
        for server, srv in cfg.get("mcp_servers", {}).items():
            live = {}
            try:
                resp = requests.post(srv["url"], timeout=2,
                                     json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                live = {t["name"]: t for t in resp.json()["result"]["tools"]}
            except (requests.RequestException, KeyError, ValueError):
                pass
            for name, meta in srv["tools"].items():
                out.append({"id": f"{server}.{name}", "owner_domain": srv["owner_domain"],
                            "write": meta["write"], "description": meta.get("description"),
                            "reachable": name in live,
                            "input_schema": live.get(name, {}).get("inputSchema")})
        return JSONResponse({"tools": out})

    async def agents(_request):
        out = []
        for client_id, agent in cfg["agents"].items():
            card, reachable = None, False
            try:
                resp = requests.get(f"{agent['url']}/.well-known/agent.json", timeout=2)
                card, reachable = resp.json(), resp.ok
            except (requests.RequestException, ValueError):
                pass
            out.append({"id": agent["id"], "client_id": client_id, "domain": agent["domain"],
                        "use_cases": agent["use_cases"], "url": agent["url"],
                        "reachable": reachable, "card": card})
        return JSONResponse({"agents": out})

    async def use_cases(_request):
        return JSONResponse({"use_cases": [
            {k: uc[k] for k in ("id", "domain", "risk_tier", "data_classification", "tools", "description")}
            for uc in cfg["use_cases"].values()]})

    return Starlette(routes=[
        Route("/health", health),
        Route("/v1/tools", tools),
        Route("/v1/agents", agents),
        Route("/v1/use-cases", use_cases),
    ])
