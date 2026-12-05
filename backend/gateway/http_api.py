"""Localhost hook API. Dedicated token; does not go through session/JWT/RBAC."""

from __future__ import annotations

import asyncio
import logging
import os
from concurrent.futures import BrokenExecutor, CancelledError as FuturesCancelled
from functools import partial

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from backend.database import db_guard_generation, db_is_down, mark_db_down, ping_db
from backend.db_guard import ExecutorFull, gateway_db_deadline_s, get_gateway_db_executor
from backend.gateway.hook import claude_output, cursor_output, handle_event
from backend.gateway.token import PATH, authorize_gateway_request, install_token_redact_filter

router = APIRouter()
install_token_redact_filter()
logger = logging.getLogger("hermes.gateway")


def _wait_mode() -> bool:
    return os.environ.get("HERMES_GATEWAY_WAIT", "0").strip().lower() in ("1", "true", "yes")


def _deny(fmt: str | None, reason: str):
    out = cursor_output if fmt == "cursor" else claude_output
    return out("deny", reason)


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
    if db_is_down():
        return _deny(fmt, "hook: database unreachable (fail-closed)")

    loop = asyncio.get_running_loop()
    deadline = gateway_db_deadline_s()
    work = partial(handle_event, event, fmt=fmt)
    executor = get_gateway_db_executor()
    gen = db_guard_generation()
    try:
        if _wait_mode():
            ok = await asyncio.wait_for(
                loop.run_in_executor(executor, ping_db),
                timeout=deadline,
            )
            if not ok:
                return _deny(fmt, "hook: database unreachable (fail-closed)")
            # Approval wait is not DB I/O; keep it off the rejecting gateway pool.
            return await asyncio.to_thread(work)
        return await asyncio.wait_for(
            loop.run_in_executor(executor, work),
            timeout=deadline,
        )
    except asyncio.TimeoutError:
        if gen == db_guard_generation():
            mark_db_down()
        logger.warning("pre-tool database deadline exceeded")
        return _deny(fmt, "hook: database unreachable (fail-closed)")
    except ExecutorFull:
        logger.warning("pre-tool overloaded (queue cap)")
        return _deny(fmt, "hook: backend overloaded (fail-closed)")
    except (asyncio.CancelledError, FuturesCancelled, BrokenExecutor):
        logger.warning("pre-tool cancelled during executor reset")
        return _deny(fmt, "hook: database unreachable (fail-closed)")
    except RuntimeError as exc:
        msg = str(exc).lower()
        if "shutdown" in msg or "broken" in msg or "executor" in msg:
            logger.warning("pre-tool executor reset (%s)", type(exc).__name__)
            return _deny(fmt, "hook: database unreachable (fail-closed)")
        logger.warning("pre-tool fail-closed (%s)", type(exc).__name__)
        return _deny(fmt, f"hook: backend unreachable (fail-closed): {type(exc).__name__}")
    except Exception as exc:
        logger.warning("pre-tool fail-closed (%s)", type(exc).__name__)
        return _deny(fmt, f"hook: backend unreachable (fail-closed): {type(exc).__name__}")
