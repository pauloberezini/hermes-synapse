"""GET routes must not create keys or directories. Admin POST creates the audit key."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.auth import create_session, ensure_user
from backend.main import app

_JWT_SECRET = "get-side-effects-test-secret"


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
    sub = f"get-{role}"
    ensure_user(sub, role=role, email=f"{sub}@example.test")
    now = int(time.time())
    return _sign_jwt(
        {"sub": sub, "roles": [role], "exp": now + 3600},
        _JWT_SECRET,
    )


def _client(token: str | None = None) -> TestClient:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return TestClient(app, headers=headers)


def _point_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from backend.audit_signing import reset_for_tests

    path = tmp_path / "audit_ed25519.key"
    monkeypatch.setenv("HERMES_AUDIT_KEY_PATH", str(path))
    monkeypatch.delenv("HERMES_REQUIRE_SIGNING", raising=False)
    reset_for_tests()
    return path


def test_audit_key_get_does_not_create_missing_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _point_key(tmp_path, monkeypatch)
    assert not path.exists()
    token = create_session()
    resp = _client(token).get("/api/governance/audit/key")
    assert resp.status_code == 404
    assert not path.exists()
    assert not Path(str(path) + ".id").exists()


@pytest.mark.parametrize("role", ["viewer", "operator", "editor"])
def test_audit_key_post_below_admin_is_403_and_does_not_create(
    role: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _point_key(tmp_path, monkeypatch)
    token = _jwt_for(role, monkeypatch)
    resp = _client(token).post("/api/governance/audit/key")
    assert resp.status_code == 403
    assert not path.exists()


def test_jwt_roles_claim_does_not_create_audit_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """RBAC-0: a roles claim is not a grant. DB viewer cannot POST the audit key."""
    path = _point_key(tmp_path, monkeypatch)
    monkeypatch.setenv("JWT_SECRET", _JWT_SECRET)
    ensure_user("get-claimed-admin", role="viewer", email="get-claimed-admin@example.test")
    now = int(time.time())
    token = _sign_jwt(
        {"sub": "get-claimed-admin", "roles": ["admin"], "exp": now + 3600},
        _JWT_SECRET,
    )
    resp = _client(token).post("/api/governance/audit/key")
    assert resp.status_code == 403
    assert not path.exists()


def test_audit_key_post_admin_creates_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _point_key(tmp_path, monkeypatch)
    token = _jwt_for("admin", monkeypatch)
    resp = _client(token).post("/api/governance/audit/key")
    assert resp.status_code == 200
    body = resp.json()
    assert path.is_file()
    assert len(body["pubkey_fingerprint"]) == 64
    assert body["public_key"]
    assert body["installation_id"]
    listed = _client(token).get("/api/governance/audit/key")
    assert listed.status_code == 200
    assert listed.json()["pubkey_fingerprint"] == body["pubkey_fingerprint"]


def test_audit_key_post_local_admin_session_creates_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _point_key(tmp_path, monkeypatch)
    token = create_session()
    resp = _client(token).post("/api/governance/audit/key")
    assert resp.status_code == 200
    assert path.is_file()


def test_audit_key_post_unauthenticated_is_401(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _point_key(tmp_path, monkeypatch)
    resp = _client().post("/api/governance/audit/key")
    assert resp.status_code == 401
    assert not path.exists()


def test_uploads_get_does_not_create_missing_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = tmp_path / "uploads"
    orig_join = os.path.join

    def join(*parts: str) -> str:
        result = orig_join(*parts)
        if result.replace("\\", "/").endswith("data/uploads"):
            return str(missing)
        return result

    monkeypatch.setattr(os.path, "join", join)
    token = create_session()
    resp = _client(token).get("/api/uploads")
    assert resp.status_code == 200
    assert resp.json() == []
    assert not missing.exists()


def test_signed_export_get_does_not_create_missing_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _point_key(tmp_path, monkeypatch)
    token = create_session()
    resp = _client(token).get("/api/governance/decisions/export.signed.json")
    assert resp.status_code in (404, 503)
    assert not path.exists()
