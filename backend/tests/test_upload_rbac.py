"""POST /api/upload requires editor-or-higher. Viewers/operators get 403 and no file."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.auth import create_session, ensure_user
from backend.main import app

_UPLOADS_DIR = (Path(__file__).resolve().parents[1] / "data" / "uploads").resolve()
_JWT_SECRET = "upload-rbac-test-secret"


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
    ensure_user(f"user-{role}", role=role, email=f"user-{role}@example.test")
    now = int(time.time())
    return _sign_jwt(
        {"sub": f"user-{role}", "roles": [role], "exp": now + 3600},
        _JWT_SECRET,
    )


def _client(token: str | None = None) -> TestClient:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return TestClient(app, headers=headers)


def _snapshot() -> set[Path]:
    if not _UPLOADS_DIR.is_dir():
        return set()
    return {p.resolve() for p in _UPLOADS_DIR.iterdir() if p.is_file() or p.is_symlink()}


def _post_upload(client: TestClient, filename: str, content: bytes = b"month,revenue\nJan,1\n"):
    return client.post(
        "/api/upload",
        files={"file": (filename, io.BytesIO(content), "text/csv")},
    )


def _cleanup_new_files(before: set[Path]) -> None:
    after = _snapshot()
    for path in after - before:
        if path.is_file() or path.is_symlink():
            path.unlink(missing_ok=True)


def test_upload_unauthenticated_is_401() -> None:
    before = _snapshot()
    try:
        response = _post_upload(_client(), "unauth.csv")
        assert response.status_code == 401
        assert _snapshot() == before
    finally:
        _cleanup_new_files(before)


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_upload_non_editor_role_is_403_and_does_not_write(role: str, monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for(role, monkeypatch)
    before = _snapshot()
    filename = f"{role}_must_not_land.csv"
    try:
        response = _post_upload(_client(token), filename)
        assert response.status_code == 403
        assert _snapshot() == before
        assert not (_UPLOADS_DIR / filename).exists()
    finally:
        _cleanup_new_files(before)


@pytest.mark.parametrize("role", ["editor", "admin"])
def test_upload_editor_or_admin_jwt_succeeds(role: str, monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for(role, monkeypatch)
    content = f"{role},ok\n".encode()
    filename = f"{role}_ok.csv"
    before = _snapshot()
    try:
        response = _post_upload(_client(token), filename, content)
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        stored = data["filename"]
        stored_path = (_UPLOADS_DIR / stored).resolve()
        assert stored_path.is_relative_to(_UPLOADS_DIR)
        assert stored_path.is_file()
        assert stored_path.read_bytes() == content
        assert data.get("original_filename", stored) == filename
    finally:
        _cleanup_new_files(before)


def test_upload_local_admin_session_still_works() -> None:
    token = create_session()
    content = b"admin-session,1\n"
    filename = "local_admin_ok.csv"
    before = _snapshot()
    try:
        response = _post_upload(_client(token), filename, content)
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        stored_path = (_UPLOADS_DIR / data["filename"]).resolve()
        assert stored_path.is_relative_to(_UPLOADS_DIR)
        assert stored_path.read_bytes() == content
    finally:
        _cleanup_new_files(before)
