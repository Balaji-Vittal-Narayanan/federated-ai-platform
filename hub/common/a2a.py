"""A2A (Agent-to-Agent) helpers: agent card + JSON-RPC message/send (subset of the A2A spec)."""
from __future__ import annotations

import uuid
from urllib.parse import urlparse

import requests


def agent_card(name: str, description: str, url: str, skills: list[dict]) -> dict:
    return {
        "name": name, "description": description, "url": f"{url}/a2a", "version": "0.1.0",
        "protocolVersion": "0.3.0", "capabilities": {"streaming": False},
        "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain", "application/json"],
        "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}, "security": [{"bearer": []}],
        "skills": skills,
    }


def parse_message(rpc: dict) -> str:
    parts = rpc["params"]["message"]["parts"]
    return " ".join(p.get("text", "") for p in parts if p.get("kind") == "text").strip()


def task_result(rpc_id, text: str, data: dict | None = None, state: str = "completed") -> dict:
    parts = [{"kind": "text", "text": text}]
    if data is not None:
        parts.append({"kind": "data", "data": data})
    return {"jsonrpc": "2.0", "id": rpc_id, "result": {
        "kind": "task", "id": uuid.uuid4().hex, "status": {"state": state},
        "artifacts": [{"artifactId": uuid.uuid4().hex, "parts": parts}]}}


def rpc_error(rpc_id, code: int, message: str, data: dict | None = None) -> dict:
    err = {"code": code, "message": message}
    if data:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": rpc_id, "error": err}


def denied(rpc_id, exc) -> dict:
    """Turn a platform refusal into a clear A2A error."""
    detail = (exc.payload or {}).get("error", {})
    prefix = {401: "Access denied", 403: "Access denied", 503: "Model unavailable", 429: "Budget exhausted"}
    label = prefix.get(exc.status, "Request failed")
    return rpc_error(rpc_id, -32003, f"{label}: {detail.get('message', 'request refused')}",
                     {"reason": detail.get("code"), "http_status": exc.status})


def message_model(rpc: dict) -> str | None:
    """Preferred model, if the caller set one in the message metadata."""
    return ((rpc.get("params", {}).get("message", {}).get("metadata") or {}).get("model")) or None


def send_message(agent_url: str, user_token: str, text: str, timeout: int = 300, model: str | None = None) -> dict:
    """Discover the agent via its card, then send a message. Returns {text, data, state} or {error}."""
    card = requests.get(f"{agent_url}/.well-known/agent.json", timeout=5).json()
    rpc = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "message/send",
           "params": {"message": {"role": "user", "messageId": uuid.uuid4().hex,
                                  "parts": [{"kind": "text", "text": text}]}}}
    if model:
        rpc["params"]["message"]["metadata"] = {"model": model}
    # Use the card's endpoint path on the address we can reach (containers advertise internal hostnames).
    endpoint = agent_url.rstrip("/") + urlparse(card["url"]).path
    reply = requests.post(endpoint, json=rpc, timeout=timeout,
                          headers={"authorization": f"Bearer {user_token}"}).json()
    if "error" in reply:
        return {"error": reply["error"]}
    task = reply["result"]
    parts = task["artifacts"][0]["parts"]
    return {"state": task["status"]["state"],
            "text": next((p["text"] for p in parts if p["kind"] == "text"), ""),
            "data": next((p["data"] for p in parts if p["kind"] == "data"), None)}


def login(idp_url: str, username: str, password: str) -> str:
    resp = requests.post(f"{idp_url}/token", json={"username": username, "password": password}, timeout=5)
    resp.raise_for_status()
    return resp.json()["access_token"]
