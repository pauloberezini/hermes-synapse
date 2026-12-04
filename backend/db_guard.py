"""Bounded DB work for gateway/status. A frozen Postgres must not fill the default executor."""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor


class ExecutorFull(RuntimeError):
    """Raised when every worker is busy; callers must fail-closed, not queue."""


class RejectingExecutor(ThreadPoolExecutor):
    """Thread pool that refuses work when every worker is busy (no queue)."""

    def __init__(self, max_workers: int, thread_name_prefix: str = ""):
        super().__init__(max_workers=max_workers, thread_name_prefix=thread_name_prefix)
        self._slots = threading.BoundedSemaphore(max_workers)

    def submit(self, fn, *args, **kwargs):
        if not self._slots.acquire(blocking=False):
            raise ExecutorFull("executor full")

        def wrapped(*a, **k):
            try:
                return fn(*a, **k)
            finally:
                self._slots.release()

        try:
            return super().submit(wrapped, *args, **kwargs)
        except Exception:
            self._slots.release()
            raise


# Two workers: one may hang on a paused socket; the other stays free for recovery.
GATEWAY_DB_EXECUTOR = RejectingExecutor(2, thread_name_prefix="hermes-gw-db")
STATUS_DB_EXECUTOR = RejectingExecutor(2, thread_name_prefix="hermes-status-db")


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        value = default
    return min(hi, max(lo, value))


def gateway_db_deadline_s() -> float:
    return _env_float("HERMES_GATEWAY_DB_DEADLINE_S", 3.2, 0.5, 4.0)


def status_ping_deadline_s() -> float:
    return _env_float("HERMES_STATUS_DB_DEADLINE_S", 3.0, 0.5, 3.5)
