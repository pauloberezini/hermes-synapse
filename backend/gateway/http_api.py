"""Localhost hook API. Dedicated token; does not go through session/JWT/RBAC."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from backend.gateway.hook import claude_output, cursor_output, handle_event
from backend.gateway.token import PATH, authorize_gateway_request, install_token_redact_filter

router = APIRouter()
install_token_redact_filter()
logger = logging.getLogger("hermes.gateway")


@router.post(PATH)
async def pre_tool(request: Request):
    denied = authorize_gateway_request(request)
    if denied is not None:
        return denied
    try:
        event = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"detail": "invalid JSON"})
    if not isinstance(event, dict):
        return JSONResponse(status_code=400, content={"detail": "invalid JSON"})
    fmt = "cursor" if (request.headers.get("X-Hermes-Hook-Format") or "").strip() == "cursor" else None
    try:
        # Blocking DB/approval work must not stall the event loop (status/health).
        return await asyncio.to_thread(handle_event, event, fmt=fmt)
    except Exception as exc:
        logger.warning("pre-tool fail-closed (%s)", type(exc).__name__)
        out = cursor_output if fmt == "cursor" else claude_output
        return out("deny", f"hook: backend unreachable (fail-closed): {type(exc).__name__}")
