"""Financial-crime MCP server: alerts, KYC profile, transaction patterns (JSON-RPC 2.0, MCP methods).

Data minimisation at source: the profile tool never returns contact details,
and the gateway redacts any personal data that still slips through.
"""
from __future__ import annotations

import json

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from hub.common.config import data_dir
from hub.common.http import health

TOOLS = [
    {"name": "get_alert", "description": "Fetch a transaction-monitoring alert",
     "inputSchema": {"type": "object", "properties": {"alert_id": {"type": "string"}}, "required": ["alert_id"]}},
    {"name": "get_customer_profile", "description": "KYC profile summary, personal data masked",
     "inputSchema": {"type": "object", "properties": {"customer_ref": {"type": "string"}}, "required": ["customer_ref"]}},
    {"name": "get_transaction_pattern", "description": "Summarised transaction pattern for the alert window",
     "inputSchema": {"type": "object", "properties": {"alert_id": {"type": "string"}}, "required": ["alert_id"]}},
    {"name": "close_alert", "description": "Close an alert with a disposition",
     "inputSchema": {"type": "object", "properties": {"alert_id": {"type": "string"}, "disposition": {"type": "string"}},
                     "required": ["alert_id", "disposition"]}},
]

PROFILE_FIELDS = ("segment", "tenure_years", "occupation", "declared_monthly_turnover_sgd", "risk_rating", "prior_alerts")


def create_app() -> Starlette:
    data = json.loads((data_dir() / "fincrime" / "alerts.json").read_text(encoding="utf-8"))

    def get_alert(alert_id: str):
        alert = data["alerts"].get(alert_id)
        if not alert:
            raise KeyError(f"alert {alert_id} not found")
        return {"alert_id": alert_id, **alert}

    def get_customer_profile(customer_ref: str):
        prof = data["profiles"].get(customer_ref)
        if not prof:
            raise KeyError(f"customer {customer_ref} not found")
        return {"customer_ref": customer_ref, **{k: prof[k] for k in PROFILE_FIELDS}}

    def get_transaction_pattern(alert_id: str):
        return {"alert_id": alert_id, "findings": data["patterns"].get(alert_id, [])}

    def close_alert(alert_id: str, disposition: str):
        return {"alert_id": alert_id, "status": "closed", "disposition": disposition}

    handlers = {"get_alert": get_alert, "get_customer_profile": get_customer_profile,
                "get_transaction_pattern": get_transaction_pattern, "close_alert": close_alert}

    async def mcp(request):
        rpc = await request.json()
        rid, method = rpc.get("id"), rpc.get("method")
        if method == "initialize":
            return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "fincrime-mcp", "version": "0.1.0"}}})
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

    return Starlette(routes=[Route("/health", health), Route("/mcp", mcp, methods=["POST"])])
