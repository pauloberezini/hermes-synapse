"""Fail-closed when the DB is unreachable: deny fast, keep /api/status live."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from urllib.parse import quote

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.gateway.token import MIN_TOKEN_LEN, PATH
from backend.main import app

CANARY = "GATEWAY_TOKEN_CANARY_VALUE_32CHRS_XX"
assert len(CANARY) >= MIN_TOKEN_LEN

BASH = {
    "session_id": "db_down_bash",
    "tool_name": "Bash",
    "tool_input": {"command": "echo should-not-run"},
}

PRETOOL_BUDGET_S = 4.0
STATUS_BUDGET_S = 1.5
SLOW_S = 2.0
PAUSE_S = 6.0
DEADLINE_ENV = "1.2"
DEADLINE_BUDGET_S = 1.7
COOLDOWN_ENV = "1"
# Cap is a fraction of HERMES_GATEWAY_DB_DEADLINE_S so an untripped breaker
# still fails this test, while staying above CI TestClient/request noise.
INSTANT_DENY_S = 0.4 * float(DEADLINE_ENV)
AUTH_DOWN_BUDGET_S = float(DEADLINE_ENV) + 0.8
MESH_PEER = {
    "node_id": "db-down-peer",
    "endpoint_url": "http://127.0.0.1:9",
    "display_name": "db-down",
    "capabilities": ["db-down-probe"],
    "status": "online",
}
TASK_BODY = {"title": "db-down-task", "description": "should-not-write"}
_JWT_SECRET = "db-down-jwt-secret"


def _client(token: str | None = CANARY) -> TestClient:
    headers = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return TestClient(app, headers=headers, client=("127.0.0.1", 50000))


def _deny_reason(body: dict) -> str:
    hook = body.get("hookSpecificOutput") or {}
    return str(hook.get("permissionDecisionReason") or body.get("user_message") or "")


def _decision(body: dict) -> str:
    hook = body.get("hookSpecificOutput") or {}
    return str(hook.get("permissionDecision") or body.get("permission") or "")


@contextmanager
def _raising_connect(*_a, **_k):
    raise sqlite3.OperationalError("could not connect to server")
    yield  # pragma: no cover


def _raising_conn(*_a, **_k):
    raise sqlite3.OperationalError("could not connect to server")


def _cut_sqlite(monkeypatch):
    from backend import database

    monkeypatch.setattr(database.SQLiteBackend, "connect", _raising_connect)
    monkeypatch.setattr(database, "_get_conn", _raising_conn)


def _free_port() -> int:
    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def test_postgres_engine_uses_short_timeouts(monkeypatch):
    import importlib.util

    pytest.importorskip("sqlalchemy")
    if importlib.util.find_spec("psycopg2") is None and importlib.util.find_spec("psycopg") is None:
        pytest.skip("psycopg2/psycopg not installed")
    from backend import database

    monkeypatch.setenv("HERMES_DB_CONNECT_TIMEOUT_S", "2")
    monkeypatch.setenv("HERMES_DB_POOL_TIMEOUT_S", "2")
    monkeypatch.setenv("HERMES_DB_STATEMENT_TIMEOUT_MS", "2500")
    backend = database.PostgresBackend("postgresql://hermes:x@127.0.0.1:9/hermes")
    assert backend._engine.pool._pre_ping is True
    assert backend._engine.pool.timeout() <= 3
    args = database._postgres_engine_kwargs()["connect_args"]
    assert 1 <= int(args["connect_timeout"]) <= 3
    assert "statement_timeout=2500" in args["options"]
    assert args["tcp_user_timeout"] == 2000


def test_pre_tool_denies_quickly_when_db_connect_raises(monkeypatch, caplog):
    _cut_sqlite(monkeypatch)
    monkeypatch.setenv("HERMES_GATEWAY_TOKEN", CANARY)
    monkeypatch.setenv("HERMES_GATEWAY_WAIT", "0")
    caplog.set_level("WARNING")

    t0 = time.monotonic()
    resp = _client().post(PATH, json=BASH)
    elapsed = time.monotonic() - t0

    assert elapsed < PRETOOL_BUDGET_S
    assert resp.status_code == 200
    body = resp.json()
    assert _decision(body) == "deny"
    reason = _deny_reason(body).lower()
    assert "fail-closed" in reason
    assert "database" in reason or "db" in reason or "unreachable" in reason
    assert CANARY not in resp.text
    assert CANARY not in caplog.text


def test_pre_tool_never_allows_read_when_db_down(monkeypatch):
    _cut_sqlite(monkeypatch)
    monkeypatch.setenv("HERMES_GATEWAY_TOKEN", CANARY)

    resp = _client().post(PATH, json={
        "session_id": "db_down_read",
        "tool_name": "Read",
        "tool_input": {"path": "a.py"},
    })
    assert resp.status_code == 200
    assert _decision(resp.json()) == "deny"


def test_status_reports_db_down_when_connect_fails(monkeypatch):
    _cut_sqlite(monkeypatch)
    t0 = time.monotonic()
    resp = _client(token=None).get("/api/status")
    elapsed = time.monotonic() - t0
    assert elapsed < STATUS_BUDGET_S
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "online"
    assert data["db"] == "down"


def test_status_reports_db_up_on_sqlite():
    resp = _client(token=None).get("/api/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "online"
    assert data["db"] == "up"


def test_repeated_status_within_ttl_hits_db_once(monkeypatch):
    """Live DB: N public /api/status calls inside the TTL share one ping."""
    from backend import database

    monkeypatch.setenv("HERMES_STATUS_PING_CACHE_S", "5")
    original = database._probe_select_1
    hits = {"n": 0}

    def _count():
        hits["n"] += 1
        return original()

    monkeypatch.setattr(database, "_probe_select_1", _count)
    client = _client(token=None)
    n = 20
    for _ in range(n):
        resp = client.get("/api/status")
        assert resp.status_code == 200, resp.text
        assert resp.json()["db"] == "up"
    assert hits["n"] == 1, f"{hits['n']} DB probes for {n} /api/status calls"


def test_status_cache_flushes_immediately_after_recovery():
    """down → up must drop a cached db=down so the next /api/status is up."""
    from backend import database, db_guard

    client = _client(token=None)
    assert client.get("/api/status").json()["db"] == "up"
    database.mark_db_down()
    db_guard._status_cached_at = time.monotonic()
    db_guard._status_cached_ok = False
    with database._get_backend().connect() as conn:
        conn.execute("SELECT 1")
    assert database.db_is_down() is False
    assert db_guard._status_cached_at == 0.0
    resp = client.get("/api/status")
    assert resp.status_code == 200
    assert resp.json()["db"] == "up"


def test_slow_pre_tool_does_not_block_status(monkeypatch):
    monkeypatch.setenv("HERMES_GATEWAY_TOKEN", CANARY)
    monkeypatch.setenv("HERMES_GATEWAY_WAIT", "0")

    started = threading.Event()

    def _slow_handle(event, *, fmt=None):
        started.set()
        time.sleep(SLOW_S)
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": "slow",
            }
        }

    monkeypatch.setattr("backend.gateway.http_api.handle_event", _slow_handle)

    port = _free_port()
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="error", lifespan="off"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    server._hermes_thread = thread
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                httpx.get(f"http://127.0.0.1:{port}/api/status", timeout=0.2)
                break
            except Exception:
                time.sleep(0.05)
        else:
            pytest.fail("uvicorn did not start")

        def _post():
            httpx.post(
                f"http://127.0.0.1:{port}{PATH}",
                json=BASH,
                headers={"Authorization": f"Bearer {CANARY}"},
                timeout=SLOW_S + 3,
            )

        poster = threading.Thread(target=_post, daemon=True)
        poster.start()
        assert started.wait(timeout=2), "pre-tool never entered handle_event"

        t0 = time.monotonic()
        status_resp = httpx.get(
            f"http://127.0.0.1:{port}/api/status", timeout=STATUS_BUDGET_S
        )
        status_elapsed = time.monotonic() - t0
        assert status_elapsed < STATUS_BUDGET_S
        assert status_resp.status_code == 200
        assert status_resp.json()["status"] == "online"
        poster.join(timeout=SLOW_S + 3)
    finally:
        _stop_uvicorn(server)


def test_unroutable_postgres_connect_fails_fast(monkeypatch):
    """Blackhole SYN must not stall the caller; join timeout keeps RED from hanging CI."""
    pytest.importorskip("sqlalchemy")
    from backend import database

    monkeypatch.setenv("HERMES_DB_CONNECT_TIMEOUT_S", "2")
    monkeypatch.setenv("HERMES_DB_POOL_TIMEOUT_S", "2")
    result: list = []

    def _run():
        t0 = time.monotonic()
        try:
            backend = database.PostgresBackend(
                "postgresql://hermes:x@192.0.2.1:5432/hermes"
            )
            with backend.connect() as conn:
                conn.cursor().execute("SELECT 1")
            result.append(("ok", time.monotonic() - t0))
        except Exception as exc:
            result.append((type(exc).__name__, time.monotonic() - t0))

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    thread.join(8)
    assert not thread.is_alive(), "Postgres connect to an unroutable host hung"
    assert result, "connect thread produced no result"
    kind, elapsed = result[0]
    assert kind != "ok"
    assert elapsed < 6


def _blocking_connect(seconds: float):
    @contextmanager
    def _cm(*_a, **_k):
        time.sleep(seconds)
        raise sqlite3.OperationalError("paused")
        yield  # pragma: no cover

    return _cm


def _fast_handle(event, *, fmt=None):
    """Healthy-path stand-in: isolate executor/queue from SQLite write contention."""
    from backend.gateway.hook import claude_output, cursor_output

    out = cursor_output if fmt == "cursor" else claude_output
    if (event.get("tool_name") or "") == "Read":
        return out("allow", "hermes gateway allow")
    return out("deny", "Pending approval for Bash. Retry this tool.")


def _start_uvicorn():
    port = _free_port()
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="error", lifespan="off"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    server._hermes_thread = thread
    thread.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            httpx.get(f"http://127.0.0.1:{port}/api/config", timeout=1.0)
            break
        except Exception:
            time.sleep(0.05)
    else:
        pytest.fail("uvicorn did not start")
    return server, port


def _stop_uvicorn(server):
    server.should_exit = True
    thread = getattr(server, "_hermes_thread", None)
    if thread is not None:
        thread.join(timeout=2)


def test_paused_pool_connection_pre_tool_denies_within_deadline(monkeypatch):
    """R1: frozen TCP (docker pause) must not wait on the driver; handler deadline denies."""
    from backend import database

    monkeypatch.setenv("HERMES_GATEWAY_TOKEN", CANARY)
    monkeypatch.setenv("HERMES_GATEWAY_WAIT", "0")
    monkeypatch.setenv("HERMES_GATEWAY_DB_DEADLINE_S", DEADLINE_ENV)
    monkeypatch.setattr(database.SQLiteBackend, "connect", _blocking_connect(PAUSE_S))
    monkeypatch.setattr(database, "_get_conn", lambda *_a, **_k: (_ for _ in ()).throw(
        sqlite3.OperationalError("paused")
    ))

    t0 = time.monotonic()
    resp = _client().post(PATH, json=BASH)
    elapsed = time.monotonic() - t0
    assert elapsed <= DEADLINE_BUDGET_S
    assert resp.status_code == 200
    assert _decision(resp.json()) == "deny"
    assert "fail-closed" in _deny_reason(resp.json()).lower()

    t0 = time.monotonic()
    read = _client().post(PATH, json={
        "session_id": "pause_read",
        "tool_name": "Read",
        "tool_input": {"path": "a.py"},
    })
    read_elapsed = time.monotonic() - t0
    assert read_elapsed <= DEADLINE_BUDGET_S
    assert _decision(read.json()) == "deny"


def test_parallel_pre_tool_and_status_stay_under_healthcheck(monkeypatch):
    """R2: burst of pre-tool + status while DB is dead must each finish ≤4s."""
    from backend import database

    monkeypatch.setenv("HERMES_GATEWAY_TOKEN", CANARY)
    monkeypatch.setenv("HERMES_GATEWAY_WAIT", "0")
    monkeypatch.setenv("HERMES_GATEWAY_DB_DEADLINE_S", "3.2")
    monkeypatch.setenv("HERMES_DB_DOWN_COOLDOWN_S", COOLDOWN_ENV)
    monkeypatch.setattr(database.SQLiteBackend, "connect", _blocking_connect(PAUSE_S))
    monkeypatch.setattr(database, "_get_conn", _raising_conn)

    server, port = _start_uvicorn()
    try:
        results: list[tuple[str, float, int, dict]] = []
        barrier = threading.Barrier(11)

        def _pre():
            barrier.wait()
            t0 = time.monotonic()
            resp = httpx.post(
                f"http://127.0.0.1:{port}{PATH}",
                json=BASH,
                headers={"Authorization": f"Bearer {CANARY}"},
                timeout=8,
            )
            results.append(("pre", time.monotonic() - t0, resp.status_code, resp.json()))

        def _status():
            barrier.wait()
            t0 = time.monotonic()
            resp = httpx.get(f"http://127.0.0.1:{port}/api/status", timeout=8)
            results.append(("status", time.monotonic() - t0, resp.status_code, resp.json()))

        threads = [threading.Thread(target=_pre, daemon=True) for _ in range(10)]
        threads.append(threading.Thread(target=_status, daemon=True))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert len(results) == 11, f"missing results: {len(results)}"
        for kind, elapsed, code, body in results:
            assert elapsed <= PRETOOL_BUDGET_S, f"{kind} took {elapsed:.2f}s"
            assert code == 200
            if kind == "pre":
                assert _decision(body) == "deny"
            else:
                assert body["db"] == "down"
                assert body["status"] == "online"
    finally:
        _stop_uvicorn(server)


def test_breaker_instant_deny_then_recovers_without_restart(monkeypatch):
    """R3: after a hung/failed DB, further calls deny immediately; recovery needs no process restart."""
    from backend import database

    blocked = {"on": True}
    original_connect = database.SQLiteBackend.connect
    original_get_conn = database._get_conn

    def _connect(self):
        if blocked["on"]:
            time.sleep(PAUSE_S)
            raise sqlite3.OperationalError("paused")
        return original_connect(self)

    def _get_conn():
        if blocked["on"]:
            raise sqlite3.OperationalError("paused")
        return original_get_conn()

    monkeypatch.setenv("HERMES_GATEWAY_TOKEN", CANARY)
    monkeypatch.setenv("HERMES_GATEWAY_WAIT", "0")
    monkeypatch.setenv("HERMES_GATEWAY_DB_DEADLINE_S", DEADLINE_ENV)
    monkeypatch.setenv("HERMES_DB_DOWN_COOLDOWN_S", COOLDOWN_ENV)
    monkeypatch.setattr(database.SQLiteBackend, "connect", _connect)
    monkeypatch.setattr(database, "_get_conn", _get_conn)

    first = _client().post(PATH, json=BASH)
    assert _decision(first.json()) == "deny"

    second_client = _client()
    t0 = time.monotonic()
    second = second_client.post(PATH, json=BASH)
    assert time.monotonic() - t0 < INSTANT_DENY_S
    assert _decision(second.json()) == "deny"

    status_client = _client(token=None)
    t0 = time.monotonic()
    status_down = status_client.get("/api/status")
    assert time.monotonic() - t0 < INSTANT_DENY_S
    assert status_down.json()["db"] == "down"

    blocked["on"] = False
    time.sleep(1.2)

    status_up = _client(token=None).get("/api/status")
    assert status_up.status_code == 200
    assert status_up.json()["db"] == "up"
    read = _client().post(PATH, json={
        "session_id": "recovered_read",
        "tool_name": "Read",
        "tool_input": {"path": "a.py"},
    })
    assert _decision(read.json()) == "allow"


def test_status_stays_fast_when_pool_dispose_blocks(monkeypatch):
    """C1: dispose/close of paused sockets must not stall /api/status on the event loop."""
    from backend import database

    class SlowEngine:
        def dispose(self, close=True):
            time.sleep(PAUSE_S)

    class FakeBackend:
        _engine = SlowEngine()

    monkeypatch.setattr(database, "_backend", FakeBackend())
    monkeypatch.setenv("HERMES_STATUS_DB_DEADLINE_S", "0.5")
    monkeypatch.setattr(database, "ping_db", lambda: time.sleep(8) or True)
    monkeypatch.setattr(database, "db_is_down", lambda: False)

    t0 = time.monotonic()
    resp = _client(token=None).get("/api/status")
    elapsed = time.monotonic() - t0
    assert elapsed <= PRETOOL_BUDGET_S
    assert resp.status_code == 200
    assert resp.json()["db"] == "down"


def _false_db_deny(body: dict) -> bool:
    reason = _deny_reason(body).lower()
    return "database unreachable" in reason or "executor full" in reason or "overloaded" in reason


def _burst(port: int, n_read: int, n_bash: int, n_status: int, timeout: float = 8.0):
    results: list[tuple[str, float, int, dict]] = []
    total = n_read + n_bash + n_status
    barrier = threading.Barrier(total)

    def _pre(kind: str, payload: dict):
        barrier.wait()
        t0 = time.monotonic()
        resp = httpx.post(
            f"http://127.0.0.1:{port}{PATH}",
            json=payload,
            headers={"Authorization": f"Bearer {CANARY}"},
            timeout=timeout,
        )
        results.append((kind, time.monotonic() - t0, resp.status_code, resp.json()))

    def _status():
        barrier.wait()
        t0 = time.monotonic()
        resp = httpx.get(f"http://127.0.0.1:{port}/api/status", timeout=timeout)
        results.append(("status", time.monotonic() - t0, resp.status_code, resp.json()))

    threads = []
    for i in range(n_read):
        payload = {
            "session_id": f"burst_read_{i}",
            "tool_name": "Read",
            "tool_input": {"path": "a.py"},
        }
        threads.append(threading.Thread(target=_pre, args=("read", payload), daemon=True))
    for i in range(n_bash):
        payload = {
            "session_id": f"burst_bash_{i}",
            "tool_name": "Bash",
            "tool_input": {"command": "echo burst"},
        }
        threads.append(threading.Thread(target=_pre, args=("bash", payload), daemon=True))
    for _ in range(n_status):
        threads.append(threading.Thread(target=_status, daemon=True))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=timeout + 2)
    return results


def test_queue_overflow_is_overload_not_db_down():
    """Queue cap deny must not block the caller or look like a DB outage."""
    from backend.db_guard import BoundedQueueExecutor, ExecutorFull

    pool = BoundedQueueExecutor(max_workers=1, max_queue=1, thread_name_prefix="t")
    started = threading.Event()
    release = threading.Event()

    def _hang():
        started.set()
        release.wait(timeout=5)

    first = pool.submit(_hang)
    assert started.wait(timeout=1)
    second = pool.submit(lambda: "queued")
    with pytest.raises(ExecutorFull):
        pool.submit(lambda: "rejected")
    release.set()
    assert first.result(timeout=2) is None
    assert second.result(timeout=2) == "queued"


def test_overload_deny_does_not_trip_breaker(monkeypatch):
    """Queue-cap deny is overload protection, not a DB outage."""
    from backend import database
    from backend.db_guard import BoundedQueueExecutor

    tiny = BoundedQueueExecutor(max_workers=1, max_queue=1, thread_name_prefix="tiny")
    started = threading.Event()
    release = threading.Event()

    def _hang(event, *, fmt=None):
        started.set()
        release.wait(timeout=8)
        return _fast_handle(event, fmt=fmt)

    monkeypatch.setenv("HERMES_GATEWAY_TOKEN", CANARY)
    monkeypatch.setenv("HERMES_GATEWAY_WAIT", "0")
    monkeypatch.setattr("backend.gateway.http_api.get_gateway_db_executor", lambda: tiny)
    monkeypatch.setattr("backend.gateway.http_api.handle_event", _hang)
    monkeypatch.setattr("backend.gateway.http_api.db_is_down", lambda: False)

    server, port = _start_uvicorn()
    try:
        results: list[dict] = []

        def _post():
            resp = httpx.post(
                f"http://127.0.0.1:{port}{PATH}",
                json={
                    "session_id": "overload",
                    "tool_name": "Read",
                    "tool_input": {"path": "a.py"},
                },
                headers={"Authorization": f"Bearer {CANARY}"},
                timeout=8,
            )
            results.append(resp.json())

        threads = [threading.Thread(target=_post, daemon=True) for _ in range(3)]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and not any(
            "overloaded" in _deny_reason(body).lower() for body in results
        ):
            time.sleep(0.02)
        assert any("overloaded" in _deny_reason(body).lower() for body in results)
        assert database.db_is_down() is False
    finally:
        release.set()
        _stop_uvicorn(server)


def test_healthy_50_pre_tool_and_20_status_no_false_db_deny(monkeypatch):
    """BUG-2a: healthy DB must not deny as unreachable under a 50/20 burst."""
    from backend import database

    monkeypatch.setenv("HERMES_GATEWAY_TOKEN", CANARY)
    monkeypatch.setenv("HERMES_GATEWAY_WAIT", "0")
    monkeypatch.setattr("backend.gateway.http_api.handle_event", _fast_handle)
    monkeypatch.setattr("backend.gateway.http_api.db_is_down", lambda: False)
    monkeypatch.setattr(database, "ping_db", lambda: True)
    monkeypatch.setattr(database, "db_is_down", lambda: False)

    server, port = _start_uvicorn()
    try:
        results = _burst(port, n_read=25, n_bash=25, n_status=20)
        assert len(results) == 70, f"missing results: {len(results)}"
        false_denies = 0
        for kind, elapsed, code, body in results:
            assert elapsed <= PRETOOL_BUDGET_S, f"{kind} took {elapsed:.2f}s"
            assert code == 200
            if kind == "status":
                assert body["db"] == "up", body
                assert body["status"] == "online"
            else:
                if _false_db_deny(body):
                    false_denies += 1
                if kind == "read":
                    assert _decision(body) == "allow", _deny_reason(body)
        assert false_denies == 0, f"{false_denies}/50 false database-unreachable denies"
    finally:
        _stop_uvicorn(server)


def test_parallel_status_single_flight_one_ping(monkeypatch):
    """BUG-2a: 20 parallel /api/status share one ping and must not report false down."""
    from backend import database

    monkeypatch.setenv("HERMES_GATEWAY_TOKEN", CANARY)
    calls = {"n": 0}

    def _counted_ping():
        calls["n"] += 1
        time.sleep(0.2)
        return True

    monkeypatch.setattr(database, "ping_db", _counted_ping)
    monkeypatch.setattr(database, "db_is_down", lambda: False)

    server, port = _start_uvicorn()
    try:
        calls["n"] = 0
        results = _burst(port, n_read=0, n_bash=0, n_status=20)
        assert len(results) == 20
        downs = 0
        for kind, elapsed, code, body in results:
            assert elapsed <= PRETOOL_BUDGET_S
            assert code == 200
            if body["db"] != "up":
                downs += 1
        assert downs == 0, f"{downs}/20 false db:down"
        assert calls["n"] == 1, f"expected single-flight ping, got {calls['n']}"
    finally:
        _stop_uvicorn(server)


def test_pause_unpause_then_healthy_burst_no_false_deny(monkeypatch):
    """BUG-2a: hung pause workers must not leave a permanent healthy-path deny rate."""
    from backend import database

    blocked = {"on": True}
    original_connect = database.SQLiteBackend.connect
    original_get_conn = database._get_conn

    def _connect(self):
        if blocked["on"]:
            time.sleep(PAUSE_S)
            raise sqlite3.OperationalError("paused")
        return original_connect(self)

    def _get_conn():
        if blocked["on"]:
            raise sqlite3.OperationalError("paused")
        return original_get_conn()

    monkeypatch.setenv("HERMES_GATEWAY_TOKEN", CANARY)
    monkeypatch.setenv("HERMES_GATEWAY_WAIT", "0")
    monkeypatch.setenv("HERMES_GATEWAY_DB_DEADLINE_S", DEADLINE_ENV)
    monkeypatch.setenv("HERMES_DB_DOWN_COOLDOWN_S", COOLDOWN_ENV)
    monkeypatch.setattr(database.SQLiteBackend, "connect", _connect)
    monkeypatch.setattr(database, "_get_conn", _get_conn)

    server, port = _start_uvicorn()
    try:
        paused = _burst(port, n_read=2, n_bash=2, n_status=0, timeout=8.0)
        assert paused
        assert all(_decision(body) == "deny" for _, _, _, body in paused)

        blocked["on"] = False
        time.sleep(PAUSE_S + 1.2)
        monkeypatch.setattr("backend.gateway.http_api.handle_event", _fast_handle)
        monkeypatch.setattr("backend.gateway.http_api.db_is_down", lambda: False)
        from backend.database import reset_db_guard_for_tests
        reset_db_guard_for_tests()

        results = _burst(port, n_read=25, n_bash=25, n_status=20)
        assert len(results) == 70
        false_denies = 0
        for kind, elapsed, code, body in results:
            assert elapsed <= PRETOOL_BUDGET_S, f"{kind} took {elapsed:.2f}s"
            assert code == 200
            if kind == "status":
                assert body["db"] == "up", body
            elif kind == "read":
                assert _decision(body) == "allow", _deny_reason(body)
            if kind != "status" and _false_db_deny(body):
                false_denies += 1
        assert false_denies == 0, f"{false_denies}/50 false denies after unpause"
    finally:
        _stop_uvicorn(server)


@pytest.mark.asyncio
async def test_event_loop_lag_under_frozen_heartbeat_and_wakeup(monkeypatch):
    """Frozen DB helpers (heartbeat, scheduler wakeup) must not stall the event loop."""
    from backend.mesh import AgentMeshRouter, MeshPeerManifest, heartbeat_register
    from backend.scheduler import scheduler as sched

    def _hang_register(self, peer):
        time.sleep(1.5)
        return peer

    monkeypatch.setattr(AgentMeshRouter, "register_peer", _hang_register)
    router = AgentMeshRouter()
    peer = MeshPeerManifest(
        node_id="lag-node",
        endpoint_url="http://127.0.0.1:9",
        display_name="lag",
    )

    lags: list[float] = []

    async def _probe():
        for _ in range(40):
            t0 = time.monotonic()
            await asyncio.sleep(0)
            lags.append(time.monotonic() - t0)
            await asyncio.sleep(0.02)

    probe = asyncio.create_task(_probe())
    hb = asyncio.create_task(heartbeat_register(router, peer, timeout_s=2.0))
    t0 = time.monotonic()
    sched._jobstores["default"].get_all_jobs()
    store_s = time.monotonic() - t0
    await asyncio.gather(probe, hb)
    assert store_s < 0.25, f"jobstore lookup blocked the loop for {store_s:.2f}s"
    assert lags, "loop probe never ran"
    assert max(lags) < 0.25, f"event loop lag {max(lags):.2f}s"


def test_executor_reset_queued_requests_are_200_deny(monkeypatch):
    """DB hang + more parallel pre-tool than workers: 100% 200 deny, 0 5xx."""
    from backend import db_guard
    from backend.db_guard import BoundedQueueExecutor, abandon_hung_db_workers

    tiny = BoundedQueueExecutor(max_workers=2, max_queue=32, thread_name_prefix="hang")
    db_guard.GATEWAY_DB_EXECUTOR = tiny
    entered = threading.Event()
    release = threading.Event()

    def _hang(event, *, fmt=None):
        entered.set()
        release.wait(timeout=12)
        time.sleep(8)
        return _fast_handle(event, fmt=fmt)

    monkeypatch.setenv("HERMES_GATEWAY_TOKEN", CANARY)
    monkeypatch.setenv("HERMES_GATEWAY_WAIT", "0")
    monkeypatch.setenv("HERMES_GATEWAY_DB_DEADLINE_S", "4")
    monkeypatch.setattr("backend.gateway.http_api.handle_event", _hang)
    monkeypatch.setattr("backend.gateway.http_api.db_is_down", lambda: False)

    n = 16
    server, port = _start_uvicorn()
    try:
        results: list[tuple[int, dict | str]] = []

        def _post():
            try:
                resp = httpx.post(
                    f"http://127.0.0.1:{port}{PATH}",
                    json=BASH,
                    headers={"Authorization": f"Bearer {CANARY}"},
                    timeout=8,
                )
                try:
                    body = resp.json()
                except Exception:
                    body = resp.text
                results.append((resp.status_code, body))
            except Exception as exc:
                results.append((0, str(exc)))

        threads = [threading.Thread(target=_post, daemon=True) for _ in range(n)]
        for thread in threads:
            thread.start()
        assert entered.wait(timeout=3), "no worker entered handle_event"
        time.sleep(0.15)
        abandon_hung_db_workers()
        for thread in threads:
            thread.join(timeout=6)
        assert len(results) == n, f"missing results: {len(results)}"
        fives = [r for r in results if r[0] >= 500 or r[0] == 0]
        assert not fives, f"{len(fives)}/{n} 5xx or transport failures: {fives[:3]}"
        for code, body in results:
            assert code == 200, (code, body)
            assert isinstance(body, dict)
            assert _decision(body) == "deny"
    finally:
        release.set()
        _stop_uvicorn(server)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sign_jwt(payload: dict, secret: str) -> str:
    header_b64 = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode())
    sig = hmac.new(
        secret.encode("utf-8"),
        f"{header_b64}.{payload_b64}".encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{header_b64}.{payload_b64}.{_b64url(sig)}"


def _jwt_for(role: str, monkeypatch: pytest.MonkeyPatch) -> str:
    from backend.auth import ensure_user

    monkeypatch.setenv("JWT_SECRET", _JWT_SECRET)
    sub = f"db-down-{role}"
    ensure_user(sub, role=role, email=f"{sub}@example.test")
    now = int(time.time())
    return _sign_jwt({"sub": sub, "roles": [role], "exp": now + 3600}, _JWT_SECRET)


def _session_client(token: str) -> TestClient:
    return TestClient(
        app,
        headers={"Authorization": f"Bearer {token}"},
        client=("127.0.0.1", 50000),
    )


def _arm_db_deadline(monkeypatch):
    monkeypatch.setenv("HERMES_GATEWAY_DB_DEADLINE_S", DEADLINE_ENV)
    monkeypatch.setenv("HERMES_DB_DOWN_COOLDOWN_S", COOLDOWN_ENV)


def _assert_db_unavailable(resp):
    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body.get("detail") == "database unavailable", body
    text = resp.text.lower()
    assert "role" not in text
    assert "admin" not in text
    assert "editor" not in text
    assert "viewer" not in text
    assert "forbidden" not in text
    assert resp.headers.get("retry-after")


def test_admin_mesh_register_is_503_when_db_connect_raises(monkeypatch):
    from backend.auth import create_session

    token = create_session()
    _arm_db_deadline(monkeypatch)
    client = _session_client(token)
    _cut_sqlite(monkeypatch)

    t0 = time.monotonic()
    resp = client.post("/api/mesh/peers/register", json=MESH_PEER)
    elapsed = time.monotonic() - t0
    assert elapsed <= AUTH_DOWN_BUDGET_S, elapsed
    _assert_db_unavailable(resp)


def test_editor_gated_write_is_503_not_role_403_when_db_down(monkeypatch):
    token = _jwt_for("editor", monkeypatch)
    _arm_db_deadline(monkeypatch)
    client = _session_client(token)
    _cut_sqlite(monkeypatch)

    t0 = time.monotonic()
    resp = client.post("/api/tasks", json=TASK_BODY)
    elapsed = time.monotonic() - t0
    assert elapsed <= AUTH_DOWN_BUDGET_S, elapsed
    _assert_db_unavailable(resp)


def test_viewer_gated_write_is_503_not_role_403_when_db_down(monkeypatch):
    token = _jwt_for("viewer", monkeypatch)
    _arm_db_deadline(monkeypatch)
    client = _session_client(token)
    _cut_sqlite(monkeypatch)

    t0 = time.monotonic()
    resp = client.post("/api/tasks", json=TASK_BODY)
    elapsed = time.monotonic() - t0
    assert elapsed <= AUTH_DOWN_BUDGET_S, elapsed
    _assert_db_unavailable(resp)


def test_authenticated_read_is_503_when_db_down(monkeypatch):
    from backend.auth import create_session

    token = create_session()
    _arm_db_deadline(monkeypatch)
    client = _session_client(token)
    _cut_sqlite(monkeypatch)

    t0 = time.monotonic()
    resp = client.get("/api/config")
    elapsed = time.monotonic() - t0
    assert elapsed <= AUTH_DOWN_BUDGET_S, elapsed
    _assert_db_unavailable(resp)
    assert "system_prompt" not in resp.text
    assert "model" not in resp.text.lower() or "database unavailable" in resp.text.lower()


def test_paused_db_auth_lookups_finish_within_deadline(monkeypatch):
    from backend import database
    from backend.auth import create_session

    token = create_session()
    _arm_db_deadline(monkeypatch)
    monkeypatch.setattr(database.SQLiteBackend, "connect", _blocking_connect(PAUSE_S))
    monkeypatch.setattr(database, "_get_conn", lambda *_a, **_k: (_ for _ in ()).throw(
        sqlite3.OperationalError("paused")
    ))
    client = _session_client(token)

    t0 = time.monotonic()
    resp = client.post("/api/mesh/peers/register", json=MESH_PEER)
    elapsed = time.monotonic() - t0
    assert elapsed <= AUTH_DOWN_BUDGET_S, elapsed
    _assert_db_unavailable(resp)


def test_ws_handshake_denies_when_db_down(monkeypatch):
    from backend.auth import create_session

    token = create_session()
    _arm_db_deadline(monkeypatch)
    client = TestClient(app)
    _cut_sqlite(monkeypatch)

    t0 = time.monotonic()
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(f"/api/ws?token={quote(token, safe='')}") as ws:
            msg = ws.receive_json()
            pytest.fail(f"websocket allowed through while db down: {msg}")
    elapsed = time.monotonic() - t0
    assert elapsed <= AUTH_DOWN_BUDGET_S, elapsed


def test_auth_503_recovers_without_restart(monkeypatch):
    from backend import database
    from backend.auth import create_session

    blocked = {"on": True}
    original_connect = database.SQLiteBackend.connect
    original_get_conn = database._get_conn

    def _connect(self):
        if blocked["on"]:
            raise sqlite3.OperationalError("paused")
        return original_connect(self)

    def _get_conn():
        if blocked["on"]:
            raise sqlite3.OperationalError("paused")
        return original_get_conn()

    token = create_session()
    viewer = _jwt_for("viewer", monkeypatch)
    _arm_db_deadline(monkeypatch)
    monkeypatch.setattr(database.SQLiteBackend, "connect", _connect)
    monkeypatch.setattr(database, "_get_conn", _get_conn)
    admin_client = _session_client(token)
    viewer_client = _session_client(viewer)

    down = admin_client.post("/api/mesh/peers/register", json=MESH_PEER)
    _assert_db_unavailable(down)
    read_down = admin_client.get("/api/config")
    _assert_db_unavailable(read_down)
    viewer_down = viewer_client.post("/api/tasks", json=TASK_BODY)
    _assert_db_unavailable(viewer_down)

    blocked["on"] = False
    time.sleep(1.2)

    read_up = admin_client.get("/api/config")
    assert read_up.status_code == 200, read_up.text
    assert "system_prompt" in read_up.json()
    reg = admin_client.post("/api/mesh/peers/register", json=MESH_PEER)
    assert reg.status_code == 200, reg.text
    viewer_up = viewer_client.post("/api/tasks", json=TASK_BODY)
    assert viewer_up.status_code == 403, viewer_up.text
    assert "role" in viewer_up.text.lower()


def _join_db_probe_threads(timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    for thread in list(threading.enumerate()):
        if thread.name == "hermes-db-probe":
            thread.join(max(0.0, deadline - time.monotonic()))
            assert not thread.is_alive(), thread.name


def test_http_recovery_503s_stay_inside_retry_after_then_stay_up(monkeypatch):
    """After DB returns, 503s stay inside Retry-After from breaker open; none after first 200.

    Window origin is breaker open (the confirmed outage that called mark_db_down),
    not restore. A deadline probe started during the outage is held on a barrier
    until after the first 200 so a late failure cannot retrip.
    """
    from backend import database
    from backend.auth import create_session

    token = create_session()
    _arm_db_deadline(monkeypatch)
    client = _session_client(token)
    status_client = _client(token=None)

    up = client.get("/api/config")
    assert up.status_code == 200, up.text
    assert "system_prompt" in up.json()
    status_up = status_client.get("/api/status")
    assert status_up.status_code == 200
    assert status_up.json()["db"] == "up"

    blocked = {"on": True}
    hang_once = {"on": True}
    original_connect = database.SQLiteBackend.connect
    original_get_conn = database._get_conn
    original_probe = database._probe_select_1
    original_mark_down = database.mark_db_down
    probe_started = threading.Event()
    probe_release = threading.Event()
    breaker_opened_at: list[float] = []

    def _mark_down():
        breaker_opened_at.append(time.monotonic())
        return original_mark_down()

    def _connect(self):
        if blocked["on"]:
            if hang_once["on"]:
                hang_once["on"] = False
                time.sleep(float(DEADLINE_ENV) + 0.5)
            raise ConnectionRefusedError("connection refused")
        return original_connect(self)

    def _get_conn():
        if blocked["on"]:
            raise ConnectionRefusedError("connection refused")
        return original_get_conn()

    def _probe():
        if (
            not probe_started.is_set()
            and threading.current_thread().name == "hermes-db-probe"
        ):
            probe_started.set()
            probe_release.wait(6)
            return False, OSError("could not connect to server")
        if blocked["on"]:
            return False, OSError("could not connect to server")
        return original_probe()

    monkeypatch.setattr(database.SQLiteBackend, "connect", _connect)
    monkeypatch.setattr(database, "_get_conn", _get_conn)
    monkeypatch.setattr(database, "_probe_select_1", _probe)
    monkeypatch.setattr(database, "mark_db_down", _mark_down)

    try:
        down = client.get("/api/config")
        _assert_db_unavailable(down)
        assert probe_started.wait(2), "deadline probe did not start"

        waited = time.monotonic() + 2.0
        while time.monotonic() < waited and not database.db_is_down():
            time.sleep(0.02)
        assert database.db_is_down() is True
        assert breaker_opened_at, "breaker did not open"
        t_breaker_open = breaker_opened_at[0]
        still_down = client.get("/api/config")
        _assert_db_unavailable(still_down)
        retry_after = int(still_down.headers["retry-after"])
        assert retry_after >= 1
        status_down = status_client.get("/api/status")
        assert status_down.status_code == 200
        assert status_down.json()["db"] == "down"

        blocked["on"] = False
        window_end = t_breaker_open + retry_after
        codes_after_restore = []
        first_200 = None
        first_200_at = None
        deadline = window_end + 1.5
        while time.monotonic() < deadline:
            resp = client.get("/api/config")
            now = time.monotonic()
            codes_after_restore.append((now, resp.status_code))
            if resp.status_code == 200:
                first_200 = resp
                first_200_at = now
                break
            _assert_db_unavailable(resp)
            time.sleep(0.05)

        assert first_200 is not None, codes_after_restore
        assert "system_prompt" in first_200.json()
        fives = [(t, c) for t, c in codes_after_restore if c == 503]
        assert fives, "cooldown must still 503 after restore until Retry-After elapses"
        for t, _code in fives:
            assert t <= window_end + 0.15, (
                f"503 at {t - t_breaker_open:.3f}s after breaker open; "
                f"Retry-After={retry_after}s"
            )
        assert first_200_at >= window_end - 0.2, (
            f"first 200 at {first_200_at - t_breaker_open:.3f}s; "
            f"Retry-After window is {retry_after}s from breaker open"
        )

        after_first = [client.get("/api/config") for _ in range(4)]
        after_first.append(status_client.get("/api/status"))
        probe_release.set()
        _join_db_probe_threads()
        after_probe = [client.get("/api/config") for _ in range(4)]
        after_probe.append(status_client.get("/api/status"))

        for resp in after_first + after_probe:
            assert resp.status_code == 200, resp.text
        assert "system_prompt" in after_first[0].json()
        for resp in (after_first[-1], after_probe[-1]):
            assert resp.json()["db"] == "up"
        assert database.db_is_down() is False
    finally:
        probe_release.set()
        _join_db_probe_threads()


def test_non_connectivity_session_lookup_does_not_trip_breaker(monkeypatch):
    """Integrity/locked lookup errors deny this request only; the next one still works."""
    from backend import database
    from backend.auth import create_session

    token = create_session()
    _arm_db_deadline(monkeypatch)
    client = _session_client(token)
    original = database.get_auth_session
    boom = {"on": True}

    def _boom(*_a, **_k):
        if boom["on"]:
            raise sqlite3.OperationalError("database is locked")
        return original(*_a, **_k)

    monkeypatch.setattr("backend.database.get_auth_session", _boom)
    resp = client.get("/api/config")
    _assert_db_unavailable(resp)
    assert "system_prompt" not in resp.text
    assert database.db_is_down() is False

    boom["on"] = False
    recovered = client.get("/api/config")
    assert recovered.status_code == 200, recovered.text
    assert "system_prompt" in recovered.json()
    assert database.db_is_down() is False


def test_non_connectivity_role_lookup_does_not_trip_breaker(monkeypatch):
    from backend import database

    token = _jwt_for("editor", monkeypatch)
    _arm_db_deadline(monkeypatch)
    client = _session_client(token)
    original = database.get_user
    boom = {"on": True}

    def _boom(*_a, **_k):
        if boom["on"]:
            raise sqlite3.IntegrityError("UNIQUE constraint failed: users.id")
        return original(*_a, **_k)

    monkeypatch.setattr("backend.database.get_user", _boom)
    resp = client.post("/api/tasks", json=TASK_BODY)
    _assert_db_unavailable(resp)
    assert database.db_is_down() is False

    boom["on"] = False
    recovered = client.post("/api/tasks", json=TASK_BODY)
    assert recovered.status_code not in (401, 503), recovered.text
    assert recovered.status_code in (200, 201), recovered.text
    assert database.db_is_down() is False


def test_sqlite_busy_is_not_a_connectivity_error():
    from backend.database import is_connectivity_error

    assert is_connectivity_error(sqlite3.OperationalError("database is locked")) is False
    assert is_connectivity_error(sqlite3.OperationalError("database is busy")) is False
    assert is_connectivity_error(sqlite3.OperationalError("could not connect to server")) is True


def test_first_auth_request_when_db_unreachable_under_2s(monkeypatch):
    """First request after the DB is unreachable must finish in under 2s (client built first)."""
    from backend import database
    from backend.auth import create_session

    token = create_session()
    monkeypatch.setenv("HERMES_GATEWAY_DB_DEADLINE_S", "3.2")
    monkeypatch.setenv("HERMES_DB_CONNECT_TIMEOUT_S", "3")
    monkeypatch.setenv("HERMES_DB_STATEMENT_TIMEOUT_MS", "3000")
    monkeypatch.setenv("HERMES_DB_DOWN_COOLDOWN_S", COOLDOWN_ENV)
    monkeypatch.setattr(database.SQLiteBackend, "connect", _blocking_connect(PAUSE_S))
    monkeypatch.setattr(database, "_get_conn", lambda *_a, **_k: (_ for _ in ()).throw(
        sqlite3.OperationalError("paused")
    ))
    client = _session_client(token)
    t0 = time.monotonic()
    resp = client.get("/api/config")
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0, elapsed
    _assert_db_unavailable(resp)


def test_auth_lookup_timeout_caps_postgres_connect_args(monkeypatch):
    pytest.importorskip("sqlalchemy")
    from backend import database
    from backend.db_guard import auth_lookup_timeout_s

    monkeypatch.setenv("HERMES_DB_CONNECT_TIMEOUT_S", "3")
    monkeypatch.setenv("HERMES_GATEWAY_DB_DEADLINE_S", "3.2")
    monkeypatch.setenv("HERMES_DB_STATEMENT_TIMEOUT_MS", "3000")
    timeout = auth_lookup_timeout_s()
    assert timeout < 2.0
    args = database._postgres_connect_args(timeout_s=timeout)
    # libpq integer seconds; values below 2 are treated as 2 — pass 2 explicitly.
    assert args["connect_timeout"] == 2
    assert args["tcp_user_timeout"] == 2000
    assert f"statement_timeout={int(timeout * 1000)}" in args["options"]


def test_authenticate_request_principal_error_is_unauthenticated(monkeypatch, caplog):
    from backend.auth import authenticate_request, create_session

    token = create_session()

    def _boom(*_a, **_k):
        raise RuntimeError("principal boom secret-user@example.test")

    monkeypatch.setattr("backend.identity.principal_from_token", _boom)
    with caplog.at_level("WARNING", logger="hermes.auth"):
        ok, principal = authenticate_request(token)
    assert ok is False
    assert principal is None
    text = caplog.text
    assert "RuntimeError" in text
    assert "secret-user@example.test" not in text
    assert "principal boom" not in text

    client = _session_client(token)
    monkeypatch.setattr("backend.identity.principal_from_token", _boom)
    resp = client.get("/api/config")
    assert resp.status_code == 401, resp.text
    assert "system_prompt" not in resp.text
    assert "role" not in resp.text.lower() or "unauthorized" in resp.text.lower()


def test_unclassified_session_lookup_error_is_503_not_allow(monkeypatch):
    """A driver error that is not a connect-timeout string must still 503, not 200."""
    from backend.auth import create_session

    token = create_session()
    _arm_db_deadline(monkeypatch)
    client = _session_client(token)

    def _boom(*_a, **_k):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr("backend.database.get_auth_session", _boom)
    t0 = time.monotonic()
    resp = client.get("/api/config")
    elapsed = time.monotonic() - t0
    assert elapsed <= AUTH_DOWN_BUDGET_S, elapsed
    _assert_db_unavailable(resp)
    assert "system_prompt" not in resp.text


def test_unclassified_role_lookup_error_is_503_not_role_403(monkeypatch):
    token = _jwt_for("editor", monkeypatch)
    _arm_db_deadline(monkeypatch)
    client = _session_client(token)

    def _boom(*_a, **_k):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr("backend.database.get_user", _boom)
    t0 = time.monotonic()
    resp = client.post("/api/tasks", json=TASK_BODY)
    elapsed = time.monotonic() - t0
    assert elapsed <= AUTH_DOWN_BUDGET_S, elapsed
    _assert_db_unavailable(resp)


def test_ws_receive_loop_closes_when_db_goes_down(monkeypatch):
    from unittest.mock import AsyncMock, patch

    from backend.auth import create_session

    token = create_session()
    _arm_db_deadline(monkeypatch)
    client = TestClient(app)

    with patch("backend.main.agent_instance.respond", new_callable=AsyncMock) as respond:
        with client.websocket_connect(f"/api/ws?token={quote(token, safe='')}") as ws:
            init = ws.receive_json()
            assert init["type"] == "init"
            _cut_sqlite(monkeypatch)
            ws.send_json({"type": "chat_message", "content": "should-not-run", "chat_id": "ws-db-down"})
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()
    respond.assert_not_called()


def test_db_down_never_allows_mesh_or_tasks(monkeypatch):
    from backend.auth import create_session

    token = create_session()
    _arm_db_deadline(monkeypatch)
    client = _session_client(token)
    _cut_sqlite(monkeypatch)

    register = client.post("/api/mesh/peers/register", json=MESH_PEER)
    dispatch = client.post("/api/mesh/dispatch", json={
        "task_id": "t1",
        "requester_node_id": "local",
        "target_node_id": "db-down-peer",
        "action": "search",
        "input_data": {},
    })
    tasks = client.post("/api/tasks", json=TASK_BODY)
    config = client.get("/api/config")
    for resp in (register, dispatch, tasks, config):
        assert resp.status_code not in (200, 201)
        _assert_db_unavailable(resp)
