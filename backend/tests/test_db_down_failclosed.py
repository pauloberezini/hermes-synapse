"""Fail-closed when the DB is unreachable: deny fast, keep /api/status live."""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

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
        server.should_exit = True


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
