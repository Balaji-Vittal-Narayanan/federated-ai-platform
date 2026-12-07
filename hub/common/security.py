"""Tokens for users and agents.

Every agent call carries two identities: the user (sub) and the agent acting for
them (act). Effective permission = user entitlement AND agent scopes AND use-case
allow-list, checked by the gateway, never by the model.
"""
from __future__ import annotations

import os
import time
import uuid

import jwt

ISSUER = "federated-ai-platform-dev-idp"
AUDIENCE = "ai-platform"


class AuthError(Exception):
    pass


def _secret() -> str:
    return os.environ.get("PLATFORM_JWT_SECRET", "dev-only-secret-change-me-0123456789abcdef")


def issue_token(sub: str, groups: list[str], scope: list[str], *, ttl: int = 900,
                act: dict | None = None, use_case: str | None = None) -> str:
    now = int(time.time())
    claims = {
        "iss": ISSUER, "aud": AUDIENCE, "sub": sub, "groups": sorted(groups),
        "scope": sorted(scope), "iat": now, "exp": now + ttl, "jti": uuid.uuid4().hex,
    }
    if act:
        claims["act"] = act
    if use_case:
        claims["uc"] = use_case
    return jwt.encode(claims, _secret(), algorithm="HS256")


def verify_token(token: str) -> dict:
    try:
        return jwt.decode(token, _secret(), algorithms=["HS256"], audience=AUDIENCE, issuer=ISSUER)
    except jwt.PyJWTError as exc:
        raise AuthError(str(exc)) from exc


def bearer_claims(request) -> dict:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        raise AuthError("missing bearer token")
    return verify_token(header.split(" ", 1)[1].strip())


def bearer_token(request) -> str:
    return request.headers.get("authorization", "").split(" ", 1)[-1].strip()
