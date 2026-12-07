"""Tech-ops MCP server: ServiceNow + observability tools (JSON-RPC 2.0, MCP methods).

Implements initialize, tools/list and tools/call over HTTP. Data comes from
sample files; point the functions at real ServiceNow / Elastic APIs in your
environment. Returns SUMMARISED findings, never raw logs.
"""
from __future__ import annotations

import json
import threading

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from hub.common.config import data_dir
from hub.common.http import health

TOOLS = [
    {"name": "get_incident", "description": "Fetch an incident from ServiceNow",
     "inputSchema": {"type": "object", "properties": {"incident_id": {"type": "string"}},
                     "required": ["incident_id"]}},
    {"name": "find_service_anomalies",
     "description": "Summarised golden-signal findings (latency, errors, saturation, memory) for an app",
     "inputSchema": {"type": "object", "properties": {"app_id": {"type": "string"},
                                                      "opened_at": {"type": "string"}},
                     "required": ["app_id"]}},
    {"name": "get_change", "description": "Fetch a change request from ServiceNow",
     "inputSchema": {"type": "object", "properties": {"change_id": {"type": "string"}}, "required": ["change_id"]}},
    {"name": "get_dependencies", "description": "Downstream services of an app, from the CMDB",
     "inputSchema": {"type": "object", "properties": {"app_id": {"type": "string"}}, "required": ["app_id"]}},
    {"name": "get_recent_incidents", "description": "Incidents on an app in the last 30 days",
     "inputSchema": {"type": "object", "properties": {"app_id": {"type": "string"}}, "required": ["app_id"]}},
    {"name": "restart_service", "description": "Restart a service (idempotent by idempotency_key)",
     "inputSchema": {"type": "object", "properties": {"service": {"type": "string"},
                                                      "idempotency_key": {"type": "string"}},
                     "required": ["service", "idempotency_key"]}},
]


def create_app() -> Starlette:
    data = json.loads((data_dir() / "tech_ops" / "observability.json").read_text(encoding="utf-8"))
    restarts: dict[str, dict] = {}
    lock = threading.Lock()

    def get_incident(incident_id: str):
        inc = data["incidents"].get(incident_id)
        if not inc:
            raise KeyError(f"incident {incident_id} not found")
        return {"incident_id": incident_id, **inc}

    def find_service_anomalies(app_id: str, opened_at: str | None = None):
        return {"app_id": app_id, "window_start": opened_at, "findings": data["findings"].get(app_id, [])}

    def restart_service(service: str, idempotency_key: str):
        with lock:
            if idempotency_key in restarts:          # retry-safe: never restart twice for one request
                return {**restarts[idempotency_key], "duplicate": True}
            result = {"service": service, "status": "restarted", "idempotency_key": idempotency_key}
            restarts[idempotency_key] = result
            return result

    def get_change(change_id: str):
        chg = data.get("changes", {}).get(change_id)
        if not chg:
            raise KeyError(f"change {change_id} not found")
        return {"change_id": change_id, **chg}

    def get_dependencies(app_id: str):
        return {"app_id": app_id, "downstream": data.get("cmdb", {}).get(app_id, [])}

    def get_recent_incidents(app_id: str):
        return {"app_id": app_id, "incidents": data.get("recent_incidents", {}).get(app_id, [])}

    handlers = {"get_incident": get_incident, "find_service_anomalies": find_service_anomalies,
                "restart_service": restart_service, "get_change": get_change,
                "get_dependencies": get_dependencies, "get_recent_incidents": get_recent_incidents}

    async def mcp(request):
        rpc = await request.json()
        rid, method = rpc.get("id"), rpc.get("method")
        if method == "initialize":
            return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "techops-mcp", "version": "0.1.0"}}})
        if method == "tools/list":
            return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        if method == "tools/call":
            params = rpc.get("params", {})
            fn = handlers.get(params.get("name"))
            if fn is None:
                return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "unknown tool"}})
            try:
                out = fn(**params.get("arguments", {}))
            except (KeyError, TypeError) as exc:
                return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": str(exc)}})
            return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": json.dumps(out)}], "structuredContent": out}})
        return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}})

    app = Starlette(routes=[Route("/health", health), Route("/mcp", mcp, methods=["POST"])])
    app.state.restarts = restarts
    return app
