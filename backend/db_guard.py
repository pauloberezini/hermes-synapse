"""Bounded DB work for gateway/status. A frozen Postgres must not fill the default executor."""

from __future__ import annotations

import asyncio
import os
import threading
import time
import logging
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger("hermes.database")


class ExecutorFull(RuntimeError):
    """Queue cap exceeded. Overload deny — not a DB-down signal."""


class BoundedQueueExecutor:
    """Thread pool with a hard cap of in-flight + queued work. Submit never blocks."""

    def __init__(self, max_workers: int, max_queue: int, thread_name_prefix: str = ""):
        self.max_workers = max_workers
        self.max_queue = max_queue
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=thread_name_prefix)
        self._slots = threading.BoundedSemaphore(max_workers + max_queue)

    def submit(self, fn, *args, **kwargs):
        if not self._slots.acquire(blocking=False):
            raise ExecutorFull("executor full")

        def wrapped(*a, **k):
            try:
                return fn(*a, **k)
            finally:
                self._slots.release()

        try:
            return self._pool.submit(wrapped, *args, **kwargs)
        except RuntimeError as exc:
            self._slots.release()
            msg = str(exc).lower()
            if "shutdown" in msg or "broken" in msg:
                raise ExecutorFull("executor reset") from exc
            raise
        except Exception:
            self._slots.release()
            raise


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        value = int(float(raw)) if raw else default
    except ValueError:
        value = default
    return min(hi, max(lo, value))


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        value = default
    return min(hi, max(lo, value))


def _pool_cap() -> int:
    try:
        from backend.database import postgres_pool_cap
        return postgres_pool_cap()
    except Exception:
        return 15


def gateway_db_workers() -> int:
    cap = max(2, _pool_cap())
    default = min(12, cap)
    return min(cap, _env_int("HERMES_GATEWAY_DB_WORKERS", default, 2, cap))


def gateway_db_queue() -> int:
    return _env_int("HERMES_GATEWAY_DB_QUEUE", 256, 8, 1024)


def gateway_db_deadline_s() -> float:
    return _env_float("HERMES_GATEWAY_DB_DEADLINE_S", 3.2, 0.5, 4.0)


def auth_lookup_timeout_s() -> float:
    """Connect/statement bound for session and user lookups. Always under 2s."""
    connect = _env_float("HERMES_DB_CONNECT_TIMEOUT_S", 3.0, 0.5, 10.0)
    return min(connect, gateway_db_deadline_s(), 1.5)


def status_ping_deadline_s() -> float:
    return _env_float("HERMES_STATUS_DB_DEADLINE_S", 3.0, 0.5, 3.5)


def status_ping_cache_s() -> float:
    return _env_float("HERMES_STATUS_PING_CACHE_S", 1.0, 0.1, 5.0)


def _new_gateway_executor() -> BoundedQueueExecutor:
    return BoundedQueueExecutor(
        max_workers=gateway_db_workers(),
        max_queue=gateway_db_queue(),
        thread_name_prefix="hermes-gw-db",
    )


def _new_status_executor() -> BoundedQueueExecutor:
    # Two workers: one probe may hang after wait_for; the other stays free for recovery.
    return BoundedQueueExecutor(max_workers=2, max_queue=2, thread_name_prefix="hermes-status-ping")


GATEWAY_DB_EXECUTOR = _new_gateway_executor()
STATUS_PING_EXECUTOR = _new_status_executor()


def get_gateway_db_executor() -> BoundedQueueExecutor:
    return GATEWAY_DB_EXECUTOR


def _shutdown_executor(executor) -> None:
    pool = getattr(executor, "_pool", executor)
    try:
        pool.shutdown(wait=False, cancel_futures=True)
    except TypeError:
        pool.shutdown(wait=False)
    except Exception:
        pass


def abandon_hung_db_workers() -> None:
    """Replace wedged pools so pause recovery does not wait for hung syscalls."""
    global GATEWAY_DB_EXECUTOR, STATUS_PING_EXECUTOR
    old_g, old_s = GATEWAY_DB_EXECUTOR, STATUS_PING_EXECUTOR
    GATEWAY_DB_EXECUTOR = _new_gateway_executor()
    STATUS_PING_EXECUTOR = _new_status_executor()
    _shutdown_executor(old_g)
    _shutdown_executor(old_s)
    clear_status_ping_cache()


def reset_executors_for_tests() -> None:
    abandon_hung_db_workers()

_status_lock: asyncio.Lock | None = None
_status_lock_loop = None
_status_cached_at = 0.0
_status_cached_ok = False


def clear_status_ping_cache() -> None:
    global _status_cached_at, _status_cached_ok
    _status_cached_at = 0.0
    _status_cached_ok = False


def _apply_status_ping_result(ok: bool, gen: int) -> bool:
    """Cache a ping unless a newer outage has opened the breaker.

    A successful ping calls mark_db_up, which advances generation while
    still up. That is not a stale result: keep the TTL cache.
    """
    global _status_cached_at, _status_cached_ok
    from backend.database import db_guard_generation, db_is_down

    if gen != db_guard_generation():
        if db_is_down():
            return False
        if not ok:
            return _status_cached_ok if _status_cached_at > 0 else True
    _status_cached_at = time.monotonic()
    _status_cached_ok = bool(ok)
    return _status_cached_ok


def _status_lock_for_loop() -> asyncio.Lock:
    global _status_lock, _status_lock_loop
    loop = asyncio.get_running_loop()
    if _status_lock is None or _status_lock_loop is not loop:
        _status_lock = asyncio.Lock()
        _status_lock_loop = loop
    return _status_lock


async def await_with_db_deadline(fn, /, *args, timeout=None):
    """Run sync DB-backed work off the event loop; fail closed on timeout or a dead pool."""
    from backend.database import (
        DatabaseUnavailable,
        db_guard_generation,
        db_is_down,
        note_deadline_timeout,
    )

    if db_is_down():
        raise DatabaseUnavailable("database unavailable")
    gen = db_guard_generation()
    limit = gateway_db_deadline_s() if timeout is None else float(timeout)
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(get_gateway_db_executor(), fn, *args),
            timeout=limit,
        )
    except asyncio.TimeoutError as exc:
        logger.warning("database lookup deadline exceeded")
        note_deadline_timeout(gen)
        raise DatabaseUnavailable("database unavailable") from exc
    except ExecutorFull as exc:
        raise DatabaseUnavailable("database unavailable") from exc
    except RuntimeError as exc:
        msg = str(exc).lower()
        if "shutdown" in msg or "broken" in msg or "executor" in msg:
            logger.warning("database lookup executor reset (%s)", type(exc).__name__)
            raise DatabaseUnavailable("database unavailable") from exc
        raise


async def cached_status_ping() -> bool:
    """Single-flight ping with a short TTL so parallel /api/status share one probe."""
    global _status_cached_at, _status_cached_ok
    from backend.database import db_guard_generation, db_is_down, note_deadline_timeout, ping_db

    if db_is_down():
        return False
    now = time.monotonic()
    if now - _status_cached_at < status_ping_cache_s() and _status_cached_at > 0:
        return _status_cached_ok

    async with _status_lock_for_loop():
        now = time.monotonic()
        if now - _status_cached_at < status_ping_cache_s() and _status_cached_at > 0:
            return _status_cached_ok
        if db_is_down():
            return False
        gen = db_guard_generation()
        try:
            loop = asyncio.get_running_loop()
            ok = await asyncio.wait_for(
                loop.run_in_executor(STATUS_PING_EXECUTOR, ping_db),
                timeout=status_ping_deadline_s(),
            )
        except asyncio.TimeoutError:
            logger.warning("database ping timed out")
            note_deadline_timeout(gen)
            ok = False
        except ExecutorFull:
            ok = False
        except asyncio.CancelledError:
            return False
        except Exception as exc:
            logger.warning("database ping failed (%s)", type(exc).__name__)
            ok = False
        return _apply_status_ping_result(bool(ok), gen)
