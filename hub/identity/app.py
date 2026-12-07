"""Development identity provider (stand-in for Keycloak / Entra ID).

POST /token           user login -> user token
POST /token/exchange  agent swaps the user's token for a short-lived, down-scoped
                      token naming both the user (sub) and the agent (act).
                      Modelled on OAuth 2.0 Token Exchange (RFC 8693).
"""
from __future__ import annotations

import hmac

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from hub.common.config import load_platform_config, load_users
from hub.common.http import error, health
from hub.common.security import AuthError, issue_token, verify_token


def create_app() -> Starlette:
    cfg = load_platform_config()
    users_cfg = load_users()

    async def token(request):
        body = await request.json()
        user = users_cfg["users"].get(body.get("username", ""))
        if not user or not hmac.compare_digest(str(body.get("password", "")), users_cfg["dev_password"]):
            return error(401, "invalid_credentials", "unknown user or wrong password")
        tok = issue_token(body["username"], user["groups"], ["user"])
        return JSONResponse({"access_token": tok, "token_type": "Bearer", "expires_in": 900})

    async def exchange(request):
        body = await request.json()
        agent = cfg["agents"].get(body.get("client_id", ""))
        if not agent or not hmac.compare_digest(str(body.get("client_secret", "")), agent["client_secret"]):
            return error(401, "invalid_client", "agent authentication failed")
        try:
            subject = verify_token(body.get("subject_token", ""))
        except AuthError as exc:
            return error(401, "invalid_subject_token", str(exc))
        if "act" in subject:
            return error(400, "nested_delegation", "re-delegating a delegated token is not allowed")

        use_case = body.get("use_case")
        if use_case not in agent["use_cases"]:
            return error(403, "use_case_not_allowed", f"agent is not registered for {use_case}")
        domain = cfg["domains"][cfg["use_cases"][use_case]["domain"]]
        if not set(subject["groups"]) & set(domain["groups"]):
            return error(403, "user_not_entitled", f"{subject['sub']} is not entitled to {use_case}")

        requested = set(body.get("scope") or agent["scopes"])
        scope = sorted(requested & set(agent["scopes"]))
        tok = issue_token(subject["sub"], subject["groups"], scope, ttl=300,
                          act={"sub": agent["client_id"], "domain": agent["domain"]}, use_case=use_case)
        return JSONResponse({"access_token": tok, "token_type": "Bearer", "expires_in": 300,
                             "issued_token_type": "urn:ietf:params:oauth:token-type:access_token"})

    return Starlette(routes=[
        Route("/health", health),
        Route("/token", token, methods=["POST"]),
        Route("/token/exchange", exchange, methods=["POST"]),
    ])
