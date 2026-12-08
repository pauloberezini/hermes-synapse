"""Admin API and CLI role changes, including denied attempts, go on the decision log."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.auth import create_session, ensure_user, set_role
from backend.decision_log import verify as verify_chain
from backend.main import app
from backend import database as db_mod

_JWT_SECRET = "set-role-test-secret"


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


def _jwt(role: str, monkeypatch: pytest.MonkeyPatch, sub: str | None = None) -> str:
    monkeypatch.setenv("JWT_SECRET", _JWT_SECRET)
    sub = sub or f"user-{role}"
    ensure_user(sub, role=role, email=f"{sub}@example.test")
    now = int(time.time())
    return _sign_jwt({"sub": sub, "exp": now + 3600}, _JWT_SECRET)


def _client(token: str) -> TestClient:
    return TestClient(app, headers={"Authorization": f"Bearer {token}"})


def _role_events(event: str) -> list[tuple]:
    return db_mod._execute(
        "SELECT event, actor_subject, reason FROM approval_decisions WHERE event = ? ORDER BY seq",
        (event,),
    )


def test_admin_api_changes_role_and_audits():
    admin = create_session()
    ensure_user("target-1", role="viewer", email="t1@example.test")
    resp = _client(admin).put("/api/users/target-1/role", json={"role": "editor"})
    assert resp.status_code == 200
    row = db_mod.get_user("target-1")
    assert row["role"] == "editor"
    events = _role_events("ROLE_CHANGED")
    assert events
    blob = " ".join(str(x) for row in events for x in row)
    assert "target-1" in blob
    assert "viewer" in blob and "editor" in blob
    assert "t1@example.test" not in blob
    assert verify_chain().ok


def test_non_admin_role_change_is_403_and_audited_as_denied(monkeypatch):
    token = _jwt("editor", monkeypatch, sub="not-admin")
    ensure_user("target-2", role="viewer")
    resp = _client(token).put("/api/users/target-2/role", json={"role": "admin"})
    assert resp.status_code == 403
    assert db_mod.get_user("target-2")["role"] == "viewer"
    import backend.auth as auth

    frozen = time.time() + auth.ROLE_DENY_WINDOW_S + 5
    monkeypatch.setattr("backend.auth._now", lambda: frozen)
    auth.flush_denied_role_change_audits()
    denied = _role_events("ROLE_CHANGE_DENIED")
    assert denied
    blob = " ".join(str(x) for row in denied for x in row)
    assert "not-admin" in blob
    assert "target-2" in blob
    assert verify_chain().ok


def test_cli_role_change_audits_cli_actor(monkeypatch):
    ensure_user("target-3", role="viewer")
    monkeypatch.setattr("backend.auth._cli_operator", lambda: "operator")
    result = set_role("target-3", "operator", actor="cli")
    assert result["role"] == "operator"
    events = _role_events("ROLE_CHANGED")
    blob = " ".join(str(x) for row in events for x in row)
    assert "cli" in blob
    assert "target-3" in blob
    assert "operator" in blob
    assert verify_chain().ok
