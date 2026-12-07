"""Platform SDK: the paved road domain teams build on.

Handles token exchange, trace propagation, and calls to the gateway and RAG
service, so a domain agent contains only domain logic.
"""
from __future__ import annotations

import uuid

import requests

from hub.common.config import service_url


class PlatformError(Exception):
    def __init__(self, status: int, payload: dict):
        self.status, self.payload = status, payload
        super().__init__(f"{status}: {payload}")


class PlatformClient:
    def __init__(self, client_id: str, client_secret: str, use_case: str):
        self.client_id, self.client_secret, self.use_case = client_id, client_secret, use_case

    def act_for(self, user_token: str, trace_id: str | None = None, model: str | None = None) -> "Session":
        resp = requests.post(f"{service_url('idp')}/token/exchange", timeout=5, json={
            "subject_token": user_token, "client_id": self.client_id,
            "client_secret": self.client_secret, "use_case": self.use_case})
        if not resp.ok:
            raise PlatformError(resp.status_code, resp.json())
        return Session(resp.json()["access_token"], self.use_case, trace_id or uuid.uuid4().hex, model)


class Session:
    """Calls made on behalf of one user, under one use case, with one trace id."""

    def __init__(self, token: str, use_case: str, trace_id: str, model: str | None = None):
        self.token, self.use_case, self.trace_id, self.model = token, use_case, trace_id, model

    def _post(self, url: str, body: dict, ok=(200,)) -> tuple[int, dict]:
        resp = requests.post(url, json=body, timeout=(2, 300), headers={
            "authorization": f"Bearer {self.token}", "x-trace-id": self.trace_id})
        data = resp.json()
        if resp.status_code not in ok:
            raise PlatformError(resp.status_code, data)
        return resp.status_code, data

    def chat(self, prompt: str, system: str | None = None, max_tokens: int = 512) -> dict:
        messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
        body = {"use_case": self.use_case, "messages": messages, "max_tokens": max_tokens}
        if self.model:
            body["model"] = self.model
        return self._post(f"{service_url('gateway')}/v1/chat", body)[1]

    def tool(self, tool: str, arguments: dict, approval_id: str | None = None) -> tuple[int, dict]:
        body = {"use_case": self.use_case, "tool": tool, "arguments": arguments}
        if approval_id:
            body["approval_id"] = approval_id
        return self._post(f"{service_url('gateway')}/v1/tools/call", body, ok=(200, 202))

    def search(self, query: str, k: int = 4) -> list[dict]:
        return self._post(f"{service_url('rag')}/v1/search", {"query": query, "k": k})[1]["results"]
