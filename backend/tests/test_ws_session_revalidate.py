"""WebSocket session is re-checked after connect for writes, expiry, and close codes."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import threading
import time
from urllib.parse import quote
from unittest.mock import AsyncMock, patch

import pytest
import uvicorn
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.auth import ROLE_CACHE_TTL_S, create_session, destroy_session, ensure_user, set_role
from backend.database import get_chat_history
from backend.main import app

# Policy close (expired/revoked/invalid). Same code as the handshake deny.
WS_CLOSE_POLICY = 1008
# Database unavailable (try again later). Same as HTTP 503 / issue #64.
WS_CLOSE_TRY_AGAIN = 1013

_JWT_SECRET = "ws-session-revalidate-secret"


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


def _jwt_for(role: str, monkeypatch: pytest.MonkeyPatch, *, ttl_s: int = 3600, sub: str | None = None) -> str:
    monkeypatch.setenv("JWT_SECRET", _JWT_SECRET)
    subject = sub or f"ws-sess-{role}"
    ensure_user(subject, role=role, email=f"{subject}@example.test")
    now = int(time.time())
    return _sign_jwt(
        {"sub": subject, "roles": [role], "exp": now + ttl_s},
        _JWT_SECRET,
    )


def _client() -> TestClient:
    from backend.auth import _MIGRATION_FLAG
    from backend.database import set_setting

    set_setting(_MIGRATION_FLAG, "1")
    return TestClient(app)


def _connect(client: TestClient, token: str):
    return client.websocket_connect(f"/api/ws?token={quote(token, safe='')}")


def _expect_close(ws, code: int) -> WebSocketDisconnect:
    with pytest.raises(WebSocketDisconnect) as excinfo:
        ws.receive_json()
    assert excinfo.value.code == code
    assert not (excinfo.value.reason or "").strip()
    return excinfo.value


def _drain_until(ws, pred, limit: int = 8):
    seen = []
    for _ in range(limit):
        msg = ws.receive_json()
        seen.append(msg)
        if pred(msg):
            return seen
    return seen


def test_role_cache_ttl_bound() -> None:
    assert ROLE_CACHE_TTL_S <= 5.0


def test_expired_jwt_side_effect_closes_without_work(monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for("operator", monkeypatch, ttl_s=3600)
    chat_id = "ws-exp-jwt"
    marker = "expired-must-not-run"

    clock = {"t": time.time()}
    monkeypatch.setattr("backend.auth.time.time", lambda: clock["t"])

    with patch("backend.main.agent_instance.respond", new_callable=AsyncMock) as respond:
        with _client() as client:
            with _connect(client, token) as ws:
                assert ws.receive_json()["type"] == "init"
                clock["t"] += 3601
                ws.send_json({"type": "chat_message", "content": marker, "chat_id": chat_id})
                _expect_close(ws, WS_CLOSE_POLICY)

    respond.assert_not_called()
    assert get_chat_history(chat_id, limit=100) == []


def test_revoked_session_side_effect_closes_without_work() -> None:
    token = create_session()
    chat_id = "ws-revoked"
    marker = "revoked-must-not-run"

    with patch("backend.main.agent_instance.respond", new_callable=AsyncMock) as respond:
        with _client() as client:
            with _connect(client, token) as ws:
                assert ws.receive_json()["type"] == "init"
                destroy_session(token)
                ws.send_json({"type": "chat_message", "content": marker, "chat_id": chat_id})
                _expect_close(ws, WS_CLOSE_POLICY)

    respond.assert_not_called()
    assert get_chat_history(chat_id, limit=100) == []


def test_demoted_role_rejects_gated_action_keeps_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    sub = "ws-sess-demote"
    token = _jwt_for("operator", monkeypatch, sub=sub)
    chat_id = "ws-demote"

    async def _respond(text: str, session_id: str = "dashboard") -> str:
        return "ok"

    with patch("backend.main.agent_instance.respond", side_effect=_respond) as respond:
        with _client() as client:
            with _connect(client, token) as ws:
                assert ws.receive_json()["type"] == "init"
                ws.send_json({"type": "chat_message", "content": "before-demote", "chat_id": chat_id})
                _drain_until(
                    ws,
                    lambda m: m.get("type") == "chat_message" and m.get("role") == "assistant",
                )
                assert respond.call_count == 1

                set_role(sub, "viewer", actor="cli")
                ws.send_json({"type": "chat_message", "content": "after-demote", "chat_id": chat_id})
                seen = _drain_until(ws, lambda m: m.get("type") == "error")
                err = seen[-1]
                assert err["type"] == "error"
                assert err["code"] == "forbidden"
                assert err["required_role"] == "operator"
                ws.send_json({"type": "ping"})
                ws.send_json({"type": "heartbeat"})
                ws.send_json({"type": "chat_message", "content": "still-viewer", "chat_id": chat_id})
                seen2 = _drain_until(ws, lambda m: m.get("type") == "error")
                assert seen2[-1]["code"] == "forbidden"

    assert respond.call_count == 1


def test_heartbeat_skips_db_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for("operator", monkeypatch)
    from backend import database as db_mod

    original_user = db_mod.get_user
    original_session = db_mod.get_auth_session
    hits = {"n": 0}

    def _user(*a, **k):
        hits["n"] += 1
        return original_user(*a, **k)

    def _session(*a, **k):
        hits["n"] += 1
        return original_session(*a, **k)

    with _client() as client:
        with _connect(client, token) as ws:
            assert ws.receive_json()["type"] == "init"
            monkeypatch.setattr(db_mod, "get_user", _user)
            monkeypatch.setattr(db_mod, "get_auth_session", _session)
            monkeypatch.setattr("backend.database.get_user", _user)
            monkeypatch.setattr("backend.database.get_auth_session", _session)
            hits["n"] = 0
            ws.send_json({"type": "ping"})
            ws.send_json({"type": "heartbeat"})
            ws.send_json({"type": "pong"})
            assert hits["n"] == 0
            ws.send_json({"type": "ping"})


def test_heartbeat_after_known_expiry_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for("operator", monkeypatch, ttl_s=1)
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="off")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        _wait_http(port)
        async def _run() -> int:
            import websockets
            from websockets.exceptions import ConnectionClosed

            uri = f"ws://127.0.0.1:{port}/api/ws?token={quote(token, safe='')}"
            async with websockets.connect(uri) as ws:
                init = json.loads(await ws.recv())
                assert init["type"] == "init"
                await asyncio.sleep(1.2)
                try:
                    await ws.send(json.dumps({"type": "ping"}))
                    msg = await asyncio.wait_for(ws.recv(), timeout=4)
                except ConnectionClosed as exc:
                    return int(exc.code)
                pytest.fail(f"heartbeat after expiry stayed open: {msg!r}")

        code = asyncio.run(_run())
        assert code == WS_CLOSE_POLICY
    finally:
        server.should_exit = True


def test_valid_session_chat_unaffected(monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for("operator", monkeypatch)
    chat_id = "ws-valid-ok"

    async def _respond(text: str, session_id: str = "dashboard") -> str:
        return "ok"

    with patch("backend.main.agent_instance.respond", side_effect=_respond) as respond:
        with _client() as client:
            with _connect(client, token) as ws:
                assert ws.receive_json()["type"] == "init"
                ws.send_json({"type": "chat_message", "content": "hello", "chat_id": chat_id})
                seen = _drain_until(
                    ws,
                    lambda m: m.get("type") == "chat_message" and m.get("role") == "assistant",
                )
    respond.assert_called_once()
    assert any(m.get("type") == "chat_message" for m in seen)


def test_db_down_mid_socket_closes_try_again(monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3

    from backend import database as db_mod

    token = create_session()

    def _raising(*_a, **_k):
        raise sqlite3.OperationalError("could not connect to server")

    with patch("backend.main.agent_instance.respond", new_callable=AsyncMock) as respond:
        with _client() as client:
            with _connect(client, token) as ws:
                assert ws.receive_json()["type"] == "init"
                monkeypatch.setattr(db_mod.SQLiteBackend, "connect", _raising)
                monkeypatch.setattr(db_mod, "_get_conn", _raising)
                ws.send_json({"type": "chat_message", "content": "nope", "chat_id": "ws-db"})
                _expect_close(ws, WS_CLOSE_TRY_AGAIN)
    respond.assert_not_called()


def test_policy_close_logs_enum_without_pii(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    token = _jwt_for("operator", monkeypatch, sub="ws-sess-log")
    clock = {"t": time.time()}
    monkeypatch.setattr("backend.auth.time.time", lambda: clock["t"])

    caplog.set_level(logging.INFO)
    with patch("backend.main.agent_instance.respond", new_callable=AsyncMock):
        with _client() as client:
            with _connect(client, token) as ws:
                assert ws.receive_json()["type"] == "init"
                clock["t"] += 3601
                ws.send_json({"type": "chat_message", "content": "x", "chat_id": "ws-log"})
                _expect_close(ws, WS_CLOSE_POLICY)

    text = caplog.text
    assert "ws_close" in text
    assert "policy" in text
    assert token not in text
    assert "ws-sess-log@example.test" not in text
    assert "example.test" not in text


def _free_port() -> int:
    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _wait_http(port: int) -> None:
    import httpx

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            httpx.get(f"http://127.0.0.1:{port}/api/status", timeout=0.2)
            return
        except Exception:
            time.sleep(0.05)
    pytest.fail("uvicorn did not start")


def test_idle_socket_closes_at_known_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for("operator", monkeypatch, ttl_s=1)
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="off")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        _wait_http(port)

        async def _run() -> int:
            import websockets
            from websockets.exceptions import ConnectionClosed

            uri = f"ws://127.0.0.1:{port}/api/ws?token={quote(token, safe='')}"
            async with websockets.connect(uri) as ws:
                init = json.loads(await ws.recv())
                assert init["type"] == "init"
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=4)
                except ConnectionClosed as exc:
                    return int(exc.code)
                pytest.fail(f"idle socket stayed open: {msg!r}")

        code = asyncio.run(_run())
        assert code == WS_CLOSE_POLICY
    finally:
        server.should_exit = True


def _drain_until_close(ws, code: int) -> None:
    with pytest.raises(WebSocketDisconnect) as excinfo:
        while True:
            ws.receive_json()
    assert excinfo.value.code == code
    assert not (excinfo.value.reason or "").strip()


def test_revoke_mid_run_cancels_and_skips_later_side_effects() -> None:
    from backend.database import save_message

    token = create_session()
    chat_id = "ws-revoke-mid-run"
    started = threading.Event()
    stages: list[str] = []

    async def _respond(text: str, session_id: str = "dashboard") -> str:
        stages.append("start")
        started.set()
        await asyncio.sleep(1.5)
        stages.append("tool")
        save_message(session_id, "assistant", "late-side-effect")
        return "late-side-effect"

    with patch("backend.main.agent_instance.respond", side_effect=_respond):
        with _client() as client:
            with _connect(client, token) as ws:
                assert ws.receive_json()["type"] == "init"
                ws.send_json({"type": "chat_message", "content": "run", "chat_id": chat_id})
                assert started.wait(timeout=2), "agent run never started"
                destroy_session(token)
                ws.send_json({"type": "chat_message", "content": "again", "chat_id": chat_id})
                _drain_until_close(ws, WS_CLOSE_POLICY)
                time.sleep(0.4)

    assert "start" in stages
    assert "tool" not in stages
    history = get_chat_history(chat_id, limit=100)
    assert not any("late-side-effect" in (m.get("content") or "") for m in history)


def test_disconnect_mid_run_cancels_without_orphan_tasks(
    recwarn: pytest.WarningsRecorder, capsys: pytest.CaptureFixture[str]
) -> None:
    token = create_session()
    started = threading.Event()
    stages: list[str] = []

    async def _respond(text: str, session_id: str = "dashboard") -> str:
        stages.append("start")
        started.set()
        await asyncio.sleep(1.5)
        stages.append("tool")
        return "late"

    async def _title(*_a, **_k) -> str:
        stages.append("title-start")
        await asyncio.sleep(1.5)
        stages.append("title-saved")
        return "late-title"

    port = _free_port()
    with patch("backend.main.agent_instance.respond", side_effect=_respond), patch(
        "backend.agent.generate_chat_title", side_effect=_title
    ):
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="off")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            _wait_http(port)

            async def _run() -> None:
                import websockets

                uri = f"ws://127.0.0.1:{port}/api/ws?token={quote(token, safe='')}"
                async with websockets.connect(uri) as ws:
                    init = json.loads(await ws.recv())
                    assert init["type"] == "init"
                    await ws.send(
                        json.dumps(
                            {"type": "chat_message", "content": "run", "chat_id": "chat_orphan"}
                        )
                    )
                    assert started.wait(timeout=2), "agent run never started"
                    await ws.close()
                # Server stays up; a missed cancel would still finish the mocked run.
                await asyncio.sleep(2.0)

            asyncio.run(_run())
        finally:
            server.should_exit = True
            thread.join(timeout=5)

    assert "start" in stages
    assert "tool" not in stages
    assert "title-saved" not in stages
    leftover = [w for w in recwarn if "destroyed but it is pending" in str(w.message)]
    assert leftover == []
    captured = capsys.readouterr()
    assert "destroyed but it is pending" not in captured.err
    assert "destroyed but it is pending" not in captured.out
