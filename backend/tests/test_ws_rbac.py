"""Role-aware WebSocket client messages: viewer is read-only; chat_message is operator+."""

from __future__ import annotations

import ast
import base64
import hashlib
import hmac
import inspect
import json
import textwrap
import time
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from backend.auth import create_session, ensure_user
from backend.database import get_chat_history, save_message
from backend.main import app, websocket_endpoint

_JWT_SECRET = "ws-rbac-test-secret"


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
    monkeypatch.setenv("JWT_SECRET", _JWT_SECRET)
    sub = f"ws-{role}"
    ensure_user(sub, role=role, email=f"{sub}@example.test")
    now = int(time.time())
    return _sign_jwt(
        {"sub": sub, "roles": [role], "exp": now + 3600},
        _JWT_SECRET,
    )


def _client() -> TestClient:
    from backend.auth import _MIGRATION_FLAG
    from backend.database import set_setting

    # TestClient lifespan calls init_db(); without this flag the one-time
    # upgrade migration would demote users seeded by the test to viewer.
    set_setting(_MIGRATION_FLAG, "1")
    return TestClient(app)


def _connect(client: TestClient, token: str):
    return client.websocket_connect(f"/api/ws?token={quote(token, safe='')}")


def _handled_client_types(func) -> set[str]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        left = ast.dump(node.left)
        if "type" not in left:
            continue
        for comparator in node.comparators:
            if isinstance(comparator, ast.Constant) and isinstance(comparator.value, str):
                found.add(comparator.value)
    return found


def test_every_handled_ws_client_type_is_classified() -> None:
    from backend.main import WS_CLIENT_MESSAGE_ROLES, WS_READONLY_CLIENT_TYPES

    handled = _handled_client_types(websocket_endpoint)
    classified = set(WS_CLIENT_MESSAGE_ROLES) | set(WS_READONLY_CLIENT_TYPES)
    unclassified = handled - classified
    assert not unclassified, f"unclassified WebSocket client message types: {sorted(unclassified)}"
    overlap = set(WS_CLIENT_MESSAGE_ROLES) & set(WS_READONLY_CLIENT_TYPES)
    assert not overlap
    for role in WS_CLIENT_MESSAGE_ROLES.values():
        assert role in {"viewer", "operator", "editor", "admin"}


def test_viewer_chat_message_is_denied_without_agent_or_history(monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for("viewer", monkeypatch)
    chat_id = "ws_viewer_denied"
    marker = "viewer-must-not-run-agent"
    before = get_chat_history(chat_id, limit=100)

    with patch("backend.main.agent_instance.respond", new_callable=AsyncMock) as respond:
        with _client() as client:
            with _connect(client, token) as ws:
                init = ws.receive_json()
                assert init["type"] == "init"
                ws.send_json(
                    {
                        "type": "chat_message",
                        "content": marker,
                        "chat_id": chat_id,
                        "attached_file": {"name": "secret.txt", "type": "text", "content": "do-not-read"},
                    }
                )
                err = ws.receive_json()
                assert err["type"] == "error"
                assert err["code"] == "forbidden"
                assert err["required_role"] == "operator"
                ws.send_json({"type": "ping"})

    respond.assert_not_called()
    after = get_chat_history(chat_id, limit=100)
    assert after == before
    assert not any(marker in (m.get("content") or "") for m in after)


def test_operator_jwt_is_operator_from_users_table(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.auth import check_rbac_permission, get_user_roles

    token = _jwt_for("operator", monkeypatch)
    assert get_user_roles(token) == ["operator"]
    assert check_rbac_permission(token, "operator") is True


@pytest.mark.parametrize("role", ["operator", "editor", "admin"])
def test_operator_and_up_chat_message_runs_agent(role: str, monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for(role, monkeypatch)
    chat_id = f"ws_chat_ok_{role}"
    marker = f"{role}-may-chat"

    async def _respond(text: str, session_id: str = "dashboard") -> str:
        save_message(session_id, "user", text)
        save_message(session_id, "assistant", "ok")
        return "ok"

    with patch("backend.main.agent_instance.respond", side_effect=_respond) as respond:
        with _client() as client:
            with _connect(client, token) as ws:
                assert ws.receive_json()["type"] == "init"
                ws.send_json({"type": "chat_message", "content": marker, "chat_id": chat_id})
                seen = []
                for _ in range(6):
                    seen.append(ws.receive_json())
                    if any(m.get("role") == "assistant" for m in seen if m.get("type") == "chat_message"):
                        break

    respond.assert_called_once()
    assert marker in (respond.call_args.args[0] if respond.call_args.args else respond.call_args.kwargs.get("user_message", ""))
    history = get_chat_history(chat_id, limit=100)
    assert any(marker in (m.get("content") or "") for m in history)


def test_viewer_read_only_socket_still_receives_init(monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for("viewer", monkeypatch)
    with _client() as client:
        with _connect(client, token) as ws:
            init = ws.receive_json()
            assert init["type"] == "init"
            assert "config" in init
            ws.send_json({"type": "ping"})
            ws.send_json({"type": "subscribe"})


def test_jwt_roles_claim_does_not_grant_chat_when_db_says_viewer(monkeypatch: pytest.MonkeyPatch) -> None:
    """RBAC-0: a roles claim is not a grant. DB viewer stays read-only on the socket."""
    monkeypatch.setenv("JWT_SECRET", _JWT_SECRET)
    ensure_user("ws-claimed-admin", role="viewer", email="ws-claimed-admin@example.test")
    now = int(time.time())
    token = _sign_jwt(
        {"sub": "ws-claimed-admin", "roles": ["admin"], "exp": now + 3600},
        _JWT_SECRET,
    )
    with patch("backend.main.agent_instance.respond", new_callable=AsyncMock) as respond:
        with _client() as client:
            with _connect(client, token) as ws:
                assert ws.receive_json()["type"] == "init"
                ws.send_json({"type": "chat_message", "content": "should-not-run", "chat_id": "ws-claim"})
                err = ws.receive_json()
                assert err["type"] == "error"
                assert err["code"] == "forbidden"
    respond.assert_not_called()


def test_local_admin_session_chat_message_still_works() -> None:
    token = create_session()
    chat_id = "ws_otp_admin"

    async def _respond(text: str, session_id: str = "dashboard") -> str:
        return "otp-ok"

    with patch("backend.main.agent_instance.respond", side_effect=_respond) as respond:
        with _client() as client:
            with _connect(client, token) as ws:
                assert ws.receive_json()["type"] == "init"
                ws.send_json({"type": "chat_message", "content": "hello from otp", "chat_id": chat_id})
                seen = []
                for _ in range(6):
                    seen.append(ws.receive_json())
                    if any(m.get("role") == "assistant" for m in seen if m.get("type") == "chat_message"):
                        break

    respond.assert_called_once()
    assert any(m.get("type") == "chat_message" for m in seen)
