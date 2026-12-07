"""AI gateway / control plane. Every model call and every tool call passes through here.

POST /v1/chat                 model call: entitlement, guardrails, residency routing, quota, audit
POST /v1/tools/call           tool call: triple permission check, human approval for writes, audit
POST /v1/approvals/{id}       a human approver approves a pending write action
GET  /v1/usage                token usage per use case (FinOps / chargeback)
GET  /v1/audit/verify         checks the audit hash chain (platform admins)
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid

import requests
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from hub.common.audit import AuditLog
from hub.common.config import load_platform_config, var_dir
from hub.common.http import error, health, trace_id
from hub.common.security import AuthError, bearer_claims
from hub.gateway.guardrails import detect_injection, redact_pii
from hub.gateway.policy import PolicyEngine
from hub.gateway.providers import ProviderError, Router


class Quota:
    def __init__(self):
        self._used: dict[tuple[str, str], int] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _day() -> str:
        return time.strftime("%Y-%m-%d")

    def remaining(self, uc: dict) -> int:
        return uc["daily_token_budget"] - self._used.get((uc["id"], self._day()), 0)

    def add(self, uc_id: str, tokens: int) -> None:
        with self._lock:
            key = (uc_id, self._day())
            self._used[key] = self._used.get(key, 0) + tokens

    def snapshot(self) -> dict:
        return {f"{uc}@{day}": n for (uc, day), n in self._used.items()}


def _redact_tree(value, found: dict):
    """Redact personal data in every string of a tool result (defence in depth)."""
    if isinstance(value, str):
        clean, hits = redact_pii(value)
        for k, v in hits.items():
            found[k] = found.get(k, 0) + v
        return clean
    if isinstance(value, list):
        return [_redact_tree(v, found) for v in value]
    if isinstance(value, dict):
        return {k: _redact_tree(v, found) for k, v in value.items()}
    return value


def _args_hash(tool: str, args: dict) -> str:
    return hashlib.sha256(json.dumps([tool, args], sort_keys=True).encode()).hexdigest()


def create_app(audit_path=None) -> Starlette:
    cfg = load_platform_config()
    policy, router, quota = PolicyEngine(cfg), Router(cfg), Quota()
    audit = AuditLog(audit_path or var_dir() / "audit.jsonl")
    approvals: dict[str, dict] = {}

    def who(claims):
        return {"user": claims.get("sub"), "agent": (claims.get("act") or {}).get("sub")}

    async def chat(request):
        tid = trace_id(request)
        try:
            claims = bearer_claims(request)
        except AuthError as exc:
            return error(401, "unauthenticated", str(exc))
        body = await request.json()
        uc = policy.use_case(body.get("use_case", ""))
        if uc is None:
            return error(404, "unknown_use_case", "use case is not registered")
        base = {"trace_id": tid, "type": "chat", "use_case": uc["id"], **who(claims)}

        ent = policy.check_entitlement(claims, uc)
        if not ent.allowed:
            audit.append({**base, "decision": "deny", "reason": ent.reason})
            return error(403, "forbidden", ent.reason)

        messages, pii = [], {}
        for msg in body.get("messages", []):
            hit = detect_injection(msg.get("content", ""))
            if hit:
                audit.append({**base, "decision": "deny", "reason": "prompt_injection", "match": hit})
                return error(400, "prompt_injection", "request blocked by guardrails")
            clean, found = redact_pii(msg.get("content", ""))
            for k, v in found.items():
                pii[k] = pii.get(k, 0) + v
            messages.append({"role": msg.get("role", "user"), "content": clean})
        if not messages:
            return error(400, "bad_request", "messages are required")

        if quota.remaining(uc) <= 0:
            audit.append({**base, "decision": "deny", "reason": "budget_exhausted"})
            return error(429, "budget_exhausted", "daily token budget used up for this use case")

        models = policy.allowed_models(uc)
        requested = body.get("model")
        if requested:
            base["requested_model"] = requested
            if requested not in cfg["models"]:
                return error(400, "unknown_model", f"{requested} is not in the model catalogue")
            if requested not in models:
                reason = (f"{requested} is not allowed for {uc['data_classification']} data "
                          f"(use case {uc['id']}); allowed: {', '.join(models)}")
                audit.append({**base, "decision": "deny", "reason": reason})
                return error(403, "model_not_allowed", reason)
            models = [requested]            # an explicit choice never silently falls back
        max_tokens = min(int(body.get("max_tokens", 512)), uc["tier"]["max_tokens"])
        try:
            result = await run_in_threadpool(router.complete, models, messages, max_tokens)
        except ProviderError as exc:
            audit.append({**base, "decision": "error", "reason": str(exc)[:300]})
            if requested:
                detail = str(exc).split("'error': '", 1)[-1].split("'}", 1)[0]
                return error(503, "model_unavailable", f"{requested} is unavailable: {detail}")
            return error(503, "no_model_available", "all allowed models failed")

        output, out_pii = redact_pii(result["text"])
        tokens = result["usage"]["input_tokens"] + result["usage"]["output_tokens"]
        quota.add(uc["id"], tokens)
        audit.append({**base, "decision": "allow", "model": result["model"], "allowed_models": models,
                      "attempts": result["attempts"], "tokens": tokens,
                      "pii_redacted_in": pii, "pii_redacted_out": out_pii})
        return JSONResponse({"output": output, "model": result["model"], "usage": result["usage"],
                             "fallbacks": [a for a in result["attempts"] if not a["ok"]], "trace_id": tid})

    async def tool_call(request):
        tid = trace_id(request)
        try:
            claims = bearer_claims(request)
        except AuthError as exc:
            return error(401, "unauthenticated", str(exc))
        body = await request.json()
        tool, args = body.get("tool", ""), body.get("arguments") or {}
        uc = policy.use_case(body.get("use_case", ""))
        if uc is None:
            return error(404, "unknown_use_case", "use case is not registered")
        base = {"trace_id": tid, "type": "tool", "use_case": uc["id"], "tool": tool, **who(claims)}

        decision = policy.check_tool(claims, uc, tool)
        if not decision.allowed:
            audit.append({**base, "decision": "deny", "reason": decision.reason})
            return error(403, "forbidden", decision.reason)

        if "approval" in decision.obligations:
            ahash = _args_hash(tool, args)
            pending = approvals.get(body.get("approval_id") or "")
            if not (pending and pending["status"] == "approved" and pending["args_hash"] == ahash
                    and pending["requester"] == claims["sub"]):
                approval_id = uuid.uuid4().hex[:12]
                approvals[approval_id] = {"status": "pending", "tool": tool, "args": args, "args_hash": ahash,
                                          "use_case": uc["id"], "requester": claims["sub"]}
                audit.append({**base, "decision": "pending_approval", "approval_id": approval_id})
                return JSONResponse({"status": "approval_required", "approval_id": approval_id}, status_code=202)
            pending["status"] = "used"
            base["approval_id"] = body["approval_id"]
            base["approved_by"] = pending["approved_by"]

        meta = policy.tool_meta(tool)
        rpc = {"jsonrpc": "2.0", "id": tid, "method": "tools/call",
               "params": {"name": meta["name"], "arguments": args}}
        headers = {"x-trace-id": tid, "x-on-behalf-of": claims["sub"], "x-agent": base["agent"] or ""}
        try:
            resp = await run_in_threadpool(requests.post, meta["url"], json=rpc, headers=headers, timeout=(2, 60))
            resp.raise_for_status()
            reply = resp.json()
        except (requests.RequestException, ValueError) as exc:
            audit.append({**base, "decision": "error", "reason": str(exc)[:300]})
            return error(502, "tool_unavailable", "tool server did not respond")
        if "error" in reply:
            audit.append({**base, "decision": "error", "reason": reply["error"].get("message")})
            return error(400, "tool_error", reply["error"].get("message", "tool error"))
        pii: dict = {}
        result = _redact_tree(reply["result"].get("structuredContent", reply["result"]), pii)
        audit.append({**base, "decision": "allow", "pii_redacted_out": pii})
        # Tool output is untrusted data: callers must not treat it as instructions.
        return JSONResponse({"result": result, "untrusted": True, "trace_id": tid})

    async def approve(request):
        try:
            claims = bearer_claims(request)
        except AuthError as exc:
            return error(401, "unauthenticated", str(exc))
        pending = approvals.get(request.path_params["approval_id"])
        if not pending or pending["status"] != "pending":
            return error(404, "not_found", "no pending approval with that id")
        uc = policy.use_case(pending["use_case"])
        decision = policy.can_approve(claims, uc, pending["requester"])
        audit.append({"type": "approval", "approval_id": request.path_params["approval_id"], "tool": pending["tool"],
                      "use_case": uc["id"], "user": claims.get("sub"),
                      "decision": "allow" if decision.allowed else "deny", "reason": decision.reason})
        if not decision.allowed:
            return error(403, "forbidden", decision.reason)
        pending.update(status="approved", approved_by=claims["sub"])
        return JSONResponse({"status": "approved", "tool": pending["tool"], "arguments": pending["args"]})

    def _admin(request):
        claims = bearer_claims(request)
        if cfg["platform"]["admin_group"] not in claims.get("groups", []):
            raise AuthError("platform admins only")
        return claims

    async def list_approvals(request):
        """Pending approvals the caller raised, or can approve."""
        try:
            claims = bearer_claims(request)
        except AuthError as exc:
            return error(401, "unauthenticated", str(exc))
        out = []
        for aid, p in approvals.items():
            if p["status"] != "pending":
                continue
            uc = policy.use_case(p["use_case"])
            can = policy.can_approve(claims, uc, p["requester"]).allowed
            if can or p["requester"] == claims.get("sub"):
                out.append({"approval_id": aid, "tool": p["tool"], "arguments": p["args"], "use_case": p["use_case"],
                            "requester": p["requester"], "can_approve": can})
        return JSONResponse({"approvals": out})

    async def audit_records(request):
        try:
            _admin(request)
        except AuthError as exc:
            return error(403, "forbidden", str(exc))
        limit = min(int(request.query_params.get("limit", 100)), 500)
        return JSONResponse({"records": audit.records()[-limit:][::-1]})

    async def usage(request):
        try:
            _admin(request)
        except AuthError as exc:
            return error(403, "forbidden", str(exc))
        return JSONResponse({"usage": quota.snapshot()})

    async def audit_verify(request):
        try:
            _admin(request)
        except AuthError as exc:
            return error(403, "forbidden", str(exc))
        ok, bad = audit.verify()
        return JSONResponse({"chain_valid": ok, "first_bad_seq": bad, "records": len(audit.records())})

    app = Starlette(routes=[
        Route("/health", health),
        Route("/v1/chat", chat, methods=["POST"]),
        Route("/v1/tools/call", tool_call, methods=["POST"]),
        Route("/v1/approvals", list_approvals),
        Route("/v1/approvals/{approval_id}", approve, methods=["POST"]),
        Route("/v1/audit/records", audit_records),
        Route("/v1/usage", usage),
        Route("/v1/audit/verify", audit_verify),
    ])
    app.state.audit = audit
    return app
