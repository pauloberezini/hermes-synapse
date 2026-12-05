"""Breaker trips only on confirmed connectivity loss, not load timeouts.

libpq connect_timeout is integer seconds and values below 2 are treated as 2;
pass 2 explicitly (tcp_user_timeout 2000ms). A failed request still 503s;
only a true outage marks the process-wide breaker after a single-flight probe.
"""

from __future__ import annotations

import os
import threading
import time

import pytest

from backend import database
from backend.decision_log import ChainLockTimeout


def _live_postgres_url() -> str:
    url = os.environ.get("HERMES_TEST_POSTGRES_URL", "").strip()
    require = os.environ.get("HERMES_REQUIRE_POSTGRES_TESTS", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    if url:
        return url
    if require:
        pytest.fail("HERMES_TEST_POSTGRES_URL is required when HERMES_REQUIRE_POSTGRES_TESTS=1")
    pytest.skip("HERMES_TEST_POSTGRES_URL not set")


def test_pool_checkout_timeout_is_not_connectivity():
    pytest.importorskip("sqlalchemy")
    from sqlalchemy.exc import TimeoutError as SATimeout

    exc = SATimeout(
        "QueuePool limit of size 2 overflow 0 reached, connection timed out, timeout 1.00"
    )
    assert database.is_connectivity_error(exc) is False


def test_query_canceled_is_not_connectivity():
    class QueryCanceled(Exception):
        pass

    assert database.is_connectivity_error(QueryCanceled("canceling statement due to statement timeout")) is False
    assert database.is_connectivity_error(RuntimeError("QueryCanceled")) is False


def test_lock_and_serialization_errors_are_not_connectivity():
    assert database.is_connectivity_error(RuntimeError("lock timeout")) is False
    assert database.is_connectivity_error(RuntimeError("could not serialize access due to concurrent update")) is False
    assert database.is_connectivity_error(ChainLockTimeout("decision chain busy")) is False
    assert database.is_connectivity_error(TimeoutError("decision chain busy")) is False


def test_true_connectivity_errors_still_match():
    assert database.is_connectivity_error(ConnectionRefusedError("connection refused")) is True
    assert database.is_connectivity_error(OSError("could not connect to server")) is True
    assert database.is_connectivity_error(OSError("could not translate host name")) is True
    assert database.is_connectivity_error(OSError("server closed the connection unexpectedly")) is True
    assert database.is_connectivity_error(OSError("connection reset by peer")) is True
    assert database.is_connectivity_error(TimeoutError("connection timed out")) is True


def test_auth_lookup_connect_timeout_is_libpq_minimum(monkeypatch):
    """int(1.5)==1 is wrong: libpq treats <2 as 2, so pass 2 and 2000ms tcp_user_timeout."""
    monkeypatch.setenv("HERMES_DB_CONNECT_TIMEOUT_S", "3")
    monkeypatch.setenv("HERMES_GATEWAY_DB_DEADLINE_S", "3.2")
    from backend.db_guard import auth_lookup_timeout_s

    timeout = auth_lookup_timeout_s()
    assert timeout == 1.5
    args = database._postgres_connect_args(timeout_s=timeout)
    assert args["connect_timeout"] == 2
    assert args["tcp_user_timeout"] == 2000
    assert "statement_timeout=1500" in args["options"]


def test_breaker_reset_between_tests_clears_down_and_probe_state():
    database.mark_db_down()
    assert database.db_is_down() is True
    gen = database.db_guard_generation()
    database.reset_db_breaker_for_tests()
    assert database.db_is_down() is False
    assert database.db_guard_generation() != gen


def test_stale_generation_cannot_retrip_after_reset():
    gen = database.db_guard_generation()
    database.reset_db_breaker_for_tests()
    database.note_connectivity_failure(ConnectionRefusedError("connection refused"), gen=gen)
    assert database.db_is_down() is False


def test_stale_backend_cannot_retrip_after_swap(monkeypatch):
    url = _live_postgres_url()
    old = database.PostgresBackend(url)
    database._set_backend_for_tests(old)
    database.reset_db_breaker_for_tests()
    database._set_backend_for_tests(database.SQLiteBackend())
    database.reset_db_breaker_for_tests()
    database.note_connectivity_failure(
        ConnectionRefusedError("connection refused"),
        backend=old,
    )
    assert database.db_is_down() is False


def test_successful_query_clears_down_so_status_agrees():
    from backend import db_guard

    database.reset_db_breaker_for_tests()
    database._set_backend_for_tests(database.SQLiteBackend())
    database.init_db()
    database.mark_db_down()
    db_guard._status_cached_at = time.monotonic()
    db_guard._status_cached_ok = False
    gen = database.db_guard_generation()
    with database._get_backend().connect() as conn:
        conn.execute("SELECT 1")
    assert database.db_is_down() is False
    assert database.db_guard_generation() != gen
    assert db_guard._status_cached_at == 0.0


def test_mark_db_up_while_already_up_keeps_status_cache():
    """up → up still advances generation for in-flight probes, but keeps the TTL cache."""
    from backend import db_guard

    database.reset_db_breaker_for_tests()
    db_guard._status_cached_at = time.monotonic()
    db_guard._status_cached_ok = True
    cached_at = db_guard._status_cached_at
    gen = database.db_guard_generation()
    database.mark_db_up()
    assert database.db_is_down() is False
    assert database.db_guard_generation() != gen
    assert db_guard._status_cached_at == cached_at
    assert db_guard._status_cached_ok is True


def test_stale_success_does_not_clear_newer_outage():
    database.reset_db_breaker_for_tests()
    gen = database.db_guard_generation()
    database.mark_db_down()
    assert database.db_is_down() is True
    database.mark_db_up(gen=gen)
    assert database.db_is_down() is True


def test_probe_query_canceled_does_not_trip_breaker(monkeypatch):
    class QueryCanceled(Exception):
        pass

    database.reset_db_breaker_for_tests()

    def _canceled():
        return False, QueryCanceled("canceling statement due to statement timeout")

    monkeypatch.setattr(database, "_probe_select_1", _canceled)
    assert database.ping_db() is True
    assert database.db_is_down() is False


def test_text_only_connection_refused_requires_probe(monkeypatch):
    database.reset_db_breaker_for_tests()
    database._set_backend_for_tests(database.SQLiteBackend())
    monkeypatch.setattr(database, "_probe_select_1", lambda: (True, None))
    tripped = database.note_connectivity_failure(RuntimeError("user said connection refused"))
    assert tripped is False
    assert database.db_is_down() is False


def test_deadline_timeout_does_not_block_on_probe(monkeypatch):
    database.reset_db_breaker_for_tests()

    def _slow():
        time.sleep(0.5)
        return False, OSError("could not connect to server")

    monkeypatch.setattr(database, "_probe_select_1", _slow)
    t0 = time.monotonic()
    database.note_deadline_timeout()
    elapsed = time.monotonic() - t0
    assert elapsed < 0.3, elapsed


def test_deadline_probe_after_reset_does_not_trip(monkeypatch):
    database.reset_db_breaker_for_tests()
    started = threading.Event()

    def _slow():
        started.set()
        time.sleep(0.25)
        return False, OSError("could not connect to server")

    monkeypatch.setattr(database, "_probe_select_1", _slow)
    database.note_deadline_timeout()
    assert started.wait(1)
    database.reset_db_breaker_for_tests()
    time.sleep(0.4)
    assert database.db_is_down() is False


def _join_probe_threads(timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    for thread in list(threading.enumerate()):
        if thread.name == "hermes-db-probe":
            thread.join(max(0.0, deadline - time.monotonic()))


def test_stale_deadline_probe_does_not_trip_after_success(monkeypatch):
    """Breaker closed at probe start; success then a failed probe must not open it."""
    database.reset_db_breaker_for_tests()
    started = threading.Event()
    release = threading.Event()

    def _gated():
        started.set()
        release.wait(2)
        return False, OSError("could not connect to server")

    monkeypatch.setattr(database, "_probe_select_1", _gated)
    assert database.db_is_down() is False
    database.note_deadline_timeout()
    assert started.wait(1)
    database.mark_db_up()
    assert database.db_is_down() is False
    release.set()
    _join_probe_threads()
    assert database.db_is_down() is False


def test_stale_deadline_probe_does_not_retrip_after_recovery(monkeypatch):
    """Probe starts while closed, then down/up, then the probe fails."""
    database.reset_db_breaker_for_tests()
    started = threading.Event()
    release = threading.Event()

    def _gated():
        started.set()
        release.wait(2)
        return False, OSError("could not connect to server")

    monkeypatch.setattr(database, "_probe_select_1", _gated)
    database.note_deadline_timeout()
    assert started.wait(1)
    database.mark_db_down()
    database.mark_db_up()
    assert database.db_is_down() is False
    release.set()
    _join_probe_threads()
    assert database.db_is_down() is False


def test_stale_connectivity_probe_does_not_trip_after_success(monkeypatch):
    database.reset_db_breaker_for_tests()
    started = threading.Event()
    release = threading.Event()

    def _gated():
        started.set()
        release.wait(2)
        return False, OSError("could not connect to server")

    monkeypatch.setattr(database, "_probe_select_1", _gated)
    errors: list[BaseException] = []

    def _run() -> None:
        try:
            database.note_connectivity_failure(RuntimeError("connection refused"))
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=_run)
    worker.start()
    assert started.wait(1)
    database.mark_db_up()
    release.set()
    worker.join(2)
    assert errors == []
    assert database.db_is_down() is False


def test_stale_status_ping_does_not_overwrite_recovery():
    from backend import db_guard

    database.reset_db_breaker_for_tests()
    stale_gen = database.db_guard_generation()
    database.mark_db_down()
    database.mark_db_up()
    db_guard._status_cached_at = time.monotonic()
    db_guard._status_cached_ok = True
    db_guard._apply_status_ping_result(False, stale_gen)
    assert db_guard._status_cached_ok is True


def test_dispose_threads_are_pruned():
    database._dispose_threads.clear()
    dead = threading.Thread(target=lambda: None, daemon=True)
    dead.start()
    dead.join()
    database._dispose_threads.append(dead)
    database.invalidate_db_pool()
    assert all(t is not dead for t in database._dispose_threads)


def test_unpooled_psycopg3_conninfo_includes_tcp_user_timeout(monkeypatch):
    captured: dict = {}
    import sys

    class _FakePsycopg:
        @staticmethod
        def connect(dsn, **kwargs):
            captured["dsn"] = dsn
            captured["kwargs"] = kwargs
            raise RuntimeError("captured")

    monkeypatch.setitem(sys.modules, "psycopg2", None)
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg)
    with pytest.raises(RuntimeError, match="captured"):
        database._unpooled_pg_connect(
            "postgresql://hermes:hermes@127.0.0.1/hermes",
            {"connect_timeout": 2, "options": "-c statement_timeout=500", "tcp_user_timeout": 2000},
        )
    assert "tcp_user_timeout=2000" in captured["dsn"]


def test_small_pool_parallel_writes_do_not_trip_breaker(monkeypatch):
    url = _live_postgres_url()
    monkeypatch.setenv("HERMES_DB_POOL_TIMEOUT_S", "1")
    monkeypatch.setenv("HERMES_DB_STATEMENT_TIMEOUT_MS", "5000")
    monkeypatch.setenv("HERMES_DB_CONNECT_TIMEOUT_S", "2")
    monkeypatch.setattr(database, "POSTGRES_POOL_SIZE", 2)
    monkeypatch.setattr(database, "POSTGRES_MAX_OVERFLOW", 0)
    backend = database.PostgresBackend(url)
    database._set_backend_for_tests(backend)
    database.reset_db_breaker_for_tests()
    try:
        errors: list[BaseException] = []

        def _one(_i: int) -> None:
            try:
                with backend.connect() as conn:
                    cur = conn.cursor()
                    cur.execute("SELECT 1")
                    cur.fetchone()
                    time.sleep(0.25)
            except BaseException as exc:
                errors.append(exc)

        ts = [threading.Thread(target=_one, args=(i,)) for i in range(16)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        assert database.db_is_down() is False
        assert errors, "pool of 2 should reject some of 16 overlapping checkouts"
        for exc in errors:
            cause = exc.__cause__ if isinstance(exc, database.DatabaseUnavailable) else exc
            assert cause is not None
            assert database.is_connectivity_error(cause) is False
    finally:
        database._set_backend_for_tests(database.SQLiteBackend())
        database.reset_db_breaker_for_tests()


def test_pool_checkout_timeout_does_not_trip_breaker(monkeypatch):
    url = _live_postgres_url()
    monkeypatch.setenv("HERMES_DB_POOL_TIMEOUT_S", "1")
    monkeypatch.setattr(database, "POSTGRES_POOL_SIZE", 1)
    monkeypatch.setattr(database, "POSTGRES_MAX_OVERFLOW", 0)
    backend = database.PostgresBackend(url)
    database._set_backend_for_tests(backend)
    database.reset_db_breaker_for_tests()
    holder = threading.Event()
    held = threading.Event()
    try:
        def _hold() -> None:
            with backend.connect() as conn:
                cur = conn.cursor()
                cur.execute("SELECT 1")
                cur.fetchone()
                held.set()
                holder.wait(5)

        t = threading.Thread(target=_hold)
        t.start()
        assert held.wait(2)
        with pytest.raises(Exception):
            with backend.connect() as conn:
                conn.cursor().execute("SELECT 1")
        assert database.db_is_down() is False
    finally:
        holder.set()
        t.join(3)
        database._set_backend_for_tests(database.SQLiteBackend())
        database.reset_db_breaker_for_tests()


def test_query_canceled_does_not_trip_breaker(monkeypatch):
    url = _live_postgres_url()
    backend = database.PostgresBackend(url)
    database._set_backend_for_tests(backend)
    database.reset_db_breaker_for_tests()
    try:
        with pytest.raises(Exception) as caught:
            with backend.connect() as conn:
                cur = conn.cursor()
                cur.execute("SET LOCAL statement_timeout = 50")
                cur.execute("SELECT pg_sleep(2)")
        cause = caught.value.__cause__ if isinstance(caught.value, database.DatabaseUnavailable) else caught.value
        assert database.is_connectivity_error(cause) is False
        assert database.db_is_down() is False
        with backend.connect() as conn:
            cur = conn.cursor()
            cur.execute("SELECT 1")
            assert cur.fetchone()[0] == 1
    finally:
        database._set_backend_for_tests(database.SQLiteBackend())
        database.reset_db_breaker_for_tests()


def test_stopped_db_trips_breaker_within_2s(monkeypatch):
    monkeypatch.setenv("HERMES_DB_CONNECT_TIMEOUT_S", "2")
    monkeypatch.setenv("HERMES_DB_DOWN_COOLDOWN_S", "3")
    backend = database.PostgresBackend("postgresql://hermes:hermes@127.0.0.1:9/hermes_test")
    database._set_backend_for_tests(backend)
    database.reset_db_breaker_for_tests()
    try:
        t0 = time.monotonic()
        with pytest.raises(database.DatabaseUnavailable):
            with backend.connect() as conn:
                conn.cursor().execute("SELECT 1")
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, elapsed
        assert database.db_is_down() is True
    finally:
        database._set_backend_for_tests(database.SQLiteBackend())
        database.reset_db_breaker_for_tests()
