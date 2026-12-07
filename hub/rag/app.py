"""Shared retrieval service. Searches only what the calling user may see.

POST /v1/search   {query, k}   -> chunks filtered by the user's groups
POST /v1/ingest                -> re-run ingestion (platform admins)
"""
from __future__ import annotations

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from hub.common.config import data_dir, load_platform_config
from hub.common.http import error, health
from hub.common.security import AuthError, bearer_claims
from hub.rag.index import HybridIndex
from hub.rag.ingest import Ingestor


def create_app(source_dir=None) -> Starlette:
    cfg = load_platform_config()
    source = source_dir or data_dir() / "knowledge"
    index = HybridIndex()
    ingestor = Ingestor(index)
    last_report = {"report": ingestor.run(source)}

    async def search(request):
        try:
            claims = bearer_claims(request)
        except AuthError as exc:
            return error(401, "unauthenticated", str(exc))
        body = await request.json()
        hits = index.search(body.get("query", ""), claims.get("groups", []), int(body.get("k", 4)))
        return JSONResponse({"results": hits})

    async def ingest(request):
        try:
            claims = bearer_claims(request)
        except AuthError as exc:
            return error(401, "unauthenticated", str(exc))
        if cfg["platform"]["admin_group"] not in claims.get("groups", []):
            return error(403, "forbidden", "platform admins only")
        last_report["report"] = ingestor.run(source)
        return JSONResponse(last_report["report"])

    async def status(_request):
        return JSONResponse({"chunks": len(index.chunks), "last_ingest": last_report["report"]})

    app = Starlette(routes=[
        Route("/health", health),
        Route("/v1/search", search, methods=["POST"]),
        Route("/v1/ingest", ingest, methods=["POST"]),
        Route("/v1/status", status),
    ])
    app.state.index, app.state.ingestor = index, ingestor
    return app
