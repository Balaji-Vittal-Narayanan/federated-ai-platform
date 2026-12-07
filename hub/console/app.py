"""Web console for testing the platform in a browser (DEV ONLY).

Serves one page and a thin API. Every action goes through the real platform:
login at the identity provider, agents over A2A, approvals and audit at the
gateway. The console holds no permissions of its own: it passes on the
signed-in user's token.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import requests
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

from hub.common.a2a import send_message
from hub.common.config import data_dir, load_platform_config, load_users, service_url
from hub.common.http import error, health
from hub.common.security import AuthError, bearer_token, verify_token
from hub.evaluation.trust import assess

PAGE = Path(__file__).with_name("index.html")


def create_app() -> Starlette:
    cfg = load_platform_config()

    def _token(request) -> str:
        tok = bearer_token(request)
        verify_token(tok)            # raises AuthError if missing or bad
        return tok

    def _gw(method: str, path: str, token: str, **kw):
        resp = requests.request(method, f"{service_url('gateway')}{path}", timeout=30,
                                headers={"authorization": f"Bearer {token}"}, **kw)
        return resp.status_code, resp.json()

    def trust_for(reply: dict, question: str) -> dict | None:
        """Deterministic trust checks for an agent answer (None when there is nothing to check)."""
        data = reply.get("data") or {}
        skill = data.get("skill")
        if "error" in reply or skill in (None, "remediation") or reply.get("state") != "completed":
            return None
        uc = cfg["use_cases"].get(skill)
        if uc is None:
            return None
        model = data.get("model")
        hosting = cfg["models"].get(model, {}).get("hosting") if model else None
        return assess(reply.get("text", ""), data.get("evidence", []), question, data.get("sources"),
                      needs_sources=uc["domain"] == "clients", model=model, model_hosting=hosting,
                      allowed_hosting=cfg["data_classifications"][uc["data_classification"]]["allowed_hosting"])

    async def page(_request):
        return FileResponse(PAGE, headers={"cache-control": "no-store"})

    async def users(_request):
        u = load_users()["users"]
        return JSONResponse({"users": [{"username": k, "groups": v["groups"]} for k, v in u.items()]})

    async def login(request):
        body = await request.json()
        password = body.get("password") or os.environ.get("DEV_PASSWORD", "dev-password")
        resp = await run_in_threadpool(requests.post, f"{service_url('idp')}/token", timeout=5,
                                       json={"username": body.get("username"), "password": password})
        if not resp.ok:
            return error(401, "login_failed", "unknown user or wrong password")
        token = resp.json()["access_token"]
        claims = verify_token(token)
        return JSONResponse({"token": token, "user": claims["sub"], "groups": claims["groups"]})

    async def agents(_request):
        out = []
        for client_id, a in cfg["agents"].items():
            card, up = None, False
            try:
                r = await run_in_threadpool(requests.get, f"{a['url']}/.well-known/agent.json", timeout=3)
                card, up = r.json(), r.ok
            except (requests.RequestException, ValueError):
                pass
            dom = cfg["domains"][a["domain"]]
            allowed = {}
            for uc_id in a["use_cases"]:
                uc = cfg["use_cases"][uc_id]
                hosting = cfg["data_classifications"][uc["data_classification"]]["allowed_hosting"]
                allowed[uc_id] = [m for m in uc["models"] if cfg["models"][m]["hosting"] in hosting]
            out.append({"id": a["id"], "domain": a["domain"], "use_cases": a["use_cases"], "up": up,
                        "card": card, "allowed_groups": dom["groups"], "allowed_models": allowed})
        catalogue = [{"id": m, "hosting": s["hosting"]} for m, s in cfg["models"].items()]
        return JSONResponse({"agents": out, "catalogue": catalogue})

    async def use_cases(_request):
        out = []
        for uc in cfg["use_cases"].values():
            hosting = cfg["data_classifications"][uc["data_classification"]]["allowed_hosting"]
            agent = next((a["id"] for a in cfg["agents"].values() if uc["id"] in a["use_cases"]), None)
            out.append({"id": uc["id"], "domain": uc["domain"], "description": uc.get("description"),
                        "risk_tier": uc["risk_tier"], "data_classification": uc["data_classification"],
                        "write_tools": uc["tier"]["write_tools"], "eval_threshold": uc["tier"]["eval_threshold"],
                        "models": [m for m in uc["models"] if cfg["models"][m]["hosting"] in hosting],
                        "tools": uc["tools"], "agent": agent,
                        "groups": cfg["domains"][uc["domain"]]["groups"]})
        return JSONResponse({"use_cases": out})

    async def ask(request):
        try:
            token = _token(request)
        except AuthError as exc:
            return error(401, "unauthenticated", str(exc))
        body = await request.json()
        agent = next((a for a in cfg["agents"].values() if a["id"] == body.get("agent")), None)
        if agent is None:
            return error(404, "unknown_agent", "no such agent")
        started = time.time()
        try:
            reply = await run_in_threadpool(send_message, agent["url"], token, body.get("text", ""), 300,
                                            body.get("model") or None)
        except requests.RequestException as exc:
            return error(502, "agent_unreachable", str(exc)[:200])
        reply["elapsed_ms"] = int((time.time() - started) * 1000)
        reply["trust"] = trust_for(reply, body.get("text", ""))
        return JSONResponse(reply)

    async def judge_answer(request):
        try:
            token = _token(request)
        except AuthError as exc:
            return error(401, "unauthenticated", str(exc))
        body = await request.json()
        use_case = body.get("use_case")
        if use_case not in cfg["use_cases"]:
            return error(404, "unknown_use_case", "no such use case")
        from hub.evaluation.judge import judge
        result = await run_in_threadpool(judge, token, use_case, body.get("question", ""), body.get("answer", ""),
                                         body.get("evidence") or [], body.get("model") or None)
        return JSONResponse(result)

    async def approvals(request):
        try:
            token = _token(request)
        except AuthError as exc:
            return error(401, "unauthenticated", str(exc))
        status, body = await run_in_threadpool(_gw, "GET", "/v1/approvals", token)
        return JSONResponse(body, status_code=status)

    async def approve(request):
        try:
            token = _token(request)
        except AuthError as exc:
            return error(401, "unauthenticated", str(exc))
        status, body = await run_in_threadpool(
            _gw, "POST", f"/v1/approvals/{request.path_params['approval_id']}", token, json={})
        return JSONResponse(body, status_code=status)

    async def models(_request):
        from hub.doctor import check
        status = {}
        rows = []
        for mid, spec in cfg["models"].items():
            ok, msg = await run_in_threadpool(check, mid, spec)
            status[mid] = ok
            rows.append({"id": mid, "provider": spec["provider"], "hosting": spec["hosting"],
                         "model": spec.get("model", "-"), "ok": ok, "detail": msg})
        routing = []
        for uc in cfg["use_cases"].values():
            hosting = cfg["data_classifications"][uc["data_classification"]]["allowed_hosting"]
            allowed = [m for m in uc["models"] if cfg["models"][m]["hosting"] in hosting]
            blocked = [m for m in uc["models"] if m not in allowed]
            routing.append({"use_case": uc["id"], "data_classification": uc["data_classification"],
                            "allowed": allowed, "blocked_by_residency": blocked,
                            "will_use": next((m for m in allowed if status[m]), None)})
        return JSONResponse({"models": rows, "routing": routing})

    async def audit(request):
        try:
            token = _token(request)
        except AuthError as exc:
            return error(401, "unauthenticated", str(exc))
        s1, verify = await run_in_threadpool(_gw, "GET", "/v1/audit/verify", token)
        if s1 != 200:
            return JSONResponse(verify, status_code=s1)
        _, records = await run_in_threadpool(_gw, "GET", "/v1/audit/records?limit=200", token)
        _, usage = await run_in_threadpool(_gw, "GET", "/v1/usage", token)
        return JSONResponse({"verify": verify, "records": records["records"], "usage": usage["usage"]})

    async def run_eval(request):
        try:
            claims = verify_token(bearer_token(request))
        except AuthError as exc:
            return error(401, "unauthenticated", str(exc))
        if cfg["platform"]["admin_group"] not in claims.get("groups", []):
            return error(403, "forbidden", "platform admins only")
        from hub.evaluation.harness import run_suite
        try:
            body = await request.json()
        except ValueError:
            body = {}
        model = body.get("model") or None
        only = body.get("use_case")
        password = os.environ.get("DEV_PASSWORD", "dev-password")
        reports = []
        for path in sorted((data_dir() / "eval").glob("*.yaml")):
            if only and path.stem != only:
                continue
            reports.append(await run_in_threadpool(run_suite, path, cfg, password, model))
        return JSONResponse({"model": model, "reports": reports})

    async def eval_suites(request):
        try:
            claims = verify_token(bearer_token(request))
        except AuthError as exc:
            return error(401, "unauthenticated", str(exc))
        if cfg["platform"]["admin_group"] not in claims.get("groups", []):
            return error(403, "forbidden", "platform admins only")
        from hub.evaluation.harness import CATEGORIES, describe_suites
        return JSONResponse({"categories": CATEGORIES, "suites": describe_suites(cfg)})

    return Starlette(routes=[
        Route("/", page),
        Route("/health", health),
        Route("/api/users", users),
        Route("/api/login", login, methods=["POST"]),
        Route("/api/agents", agents),
        Route("/api/use-cases", use_cases),
        Route("/api/ask", ask, methods=["POST"]),
        Route("/api/judge", judge_answer, methods=["POST"]),
        Route("/api/approvals", approvals),
        Route("/api/approvals/{approval_id}", approve, methods=["POST"]),
        Route("/api/models", models),
        Route("/api/audit", audit),
        Route("/api/eval", run_eval, methods=["POST"]),
        Route("/api/eval/suites", eval_suites),
    ])
