"""Small helpers shared by every service."""
from __future__ import annotations

import json
import logging
import sys
import uuid

from starlette.responses import JSONResponse


def error(status: int, code: str, message: str, **extra) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, **extra}}, status_code=status)


def trace_id(request) -> str:
    return request.headers.get("x-trace-id") or uuid.uuid4().hex


async def health(_request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


class JsonFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({"level": record.levelname, "logger": record.name, "msg": record.getMessage()})


def configure_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
