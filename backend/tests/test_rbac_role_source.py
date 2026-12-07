"""Role source: DB over token claims, viewer default, demotion, revoke, fail-closed."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.auth import (
    ROLE_CACHE_TTL_S,
    check_rbac_permission,
    create_session,
    destroy_session,
    ensure_user,
    get_user_roles,
    reset_in_memory_auth_state,
)
from backend.identity import principal_from_token
from backend.main import app

_UPLOADS_DIR = (Path(__file__).resolve().parents[1] / "data" / "uploads").resolve()
_JWT_SECRET = "role-source-test-secret"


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


def _client(token: str | None = None) -> TestClient:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return TestClient(app, headers=headers)


def _post_upload(token: str, filename: str = "probe.csv"):
    return _client(token).post(
        "/api/upload",
        files={"file": (filename, io.BytesIO(b"a,b\n1,2\n"), "text/csv")},
    )


def test_jwt_without_roles_claim_is_viewer_and_write_is_403(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", _JWT_SECRET)
    now = int(time.time())
    token = _sign_jwt({"sub": "jwt-no-roles", "exp": now + 3600}, _JWT_SECRET)
    assert get_user_roles(token) == ["viewer"]
    assert check_rbac_permission(token, "editor") is False
    assert _post_upload(token).status_code == 403


def test_jwt_roles_claim_still_403_when_owner_email_set(monkeypatch):
    monkeypatch.setenv("HERMES_OWNER_EMAIL", "owner-claim@example.test")
    monkeypatch.setenv("JWT_SECRET", _JWT_SECRET)
    ensure_user("forged-admin", role="viewer", email="forged@example.test")
    now = int(time.time())
    token = _sign_jwt(
        {"sub": "forged-admin", "roles": ["admin"], "exp": now + 3600},
        _JWT_SECRET,
    )
    assert get_user_roles(token) == ["viewer"]
    assert check_rbac_permission(token, "admin") is False
    assert _post_upload(token).status_code == 403


def test_jwt_roles_claim_is_ignored_when_db_says_viewer(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", _JWT_SECRET)
    ensure_user("jwt-claimed-admin", role="viewer", email="claimed@example.test")
    now = int(time.time())
    token = _sign_jwt(
        {"sub": "jwt-claimed-admin", "roles": ["admin"], "exp": now + 3600},
        _JWT_SECRET,
    )
    assert get_user_roles(token) == ["viewer"]
    assert check_rbac_permission(token, "admin") is False


def test_otp_non_owner_is_viewer():
    ensure_user("owner-otp", role="admin", email="owner@example.test")
    ensure_user("other-otp", role="viewer", email="other@example.test")
    token = create_session(subject="other-otp")
    assert get_user_roles(token) == ["viewer"]
    assert check_rbac_permission(token, "editor") is False
    principal = principal_from_token(token)
    assert principal.subject == "other-otp"
    assert "admin" not in principal.roles


def test_otp_owner_is_admin():
    token = create_session()
    assert get_user_roles(token) == ["admin"]
    assert check_rbac_permission(token, "admin") is True
    principal = principal_from_token(token)
    assert principal.subject == "local-admin"
    assert "admin" in principal.roles


def test_otp_with_owner_email_is_admin_on_fresh_install(monkeypatch):
    from backend.auth import _MIGRATION_FLAG, migrate_user_roles
    from backend import database as db_mod

    monkeypatch.setenv("HERMES_OWNER_EMAIL", "owner-f1@example.test")
    db_mod._execute("DELETE FROM users")
    db_mod._execute("DELETE FROM app_settings WHERE key = ?", (_MIGRATION_FLAG,))
    migrate_user_roles()
    token = create_session()
    assert get_user_roles(token) == ["admin"]
    assert check_rbac_permission(token, "admin") is True
    principal = principal_from_token(token)
    row = db_mod.get_user(principal.subject)
    assert row is not None
    assert (row.get("email") or "").lower() == "owner-f1@example.test"
    assert row.get("role") == "admin"
    assert principal.subject != "local-admin"


def test_otp_stays_admin_after_upgrade_when_owner_email_set(monkeypatch):
    from backend.auth import _MIGRATION_FLAG, migrate_user_roles
    from backend import database as db_mod

    ensure_user("local-admin", role="admin")
    monkeypatch.setenv("HERMES_OWNER_EMAIL", "owner-upgrade@example.test")
    db_mod._execute("DELETE FROM app_settings WHERE key = ?", (_MIGRATION_FLAG,))
    migrate_user_roles()
    assert (db_mod.get_user("local-admin") or {}).get("role") == "viewer"
    token = create_session()
    assert get_user_roles(token) == ["admin"]
    assert check_rbac_permission(token, "admin") is True
    principal = principal_from_token(token)
    assert (db_mod.get_user(principal.subject) or {}).get("role") == "admin"


def test_otp_without_owner_email_keeps_first_unpinned_admin(monkeypatch):
    monkeypatch.delenv("HERMES_OWNER_EMAIL", raising=False)
    token = create_session()
    assert get_user_roles(token) == ["admin"]
    assert principal_from_token(token).subject == "local-admin"


def test_demoting_owner_applies_to_otp_session(monkeypatch):
    from backend.auth import _MIGRATION_FLAG, migrate_user_roles, set_role
    from backend import database as db_mod

    monkeypatch.setenv("HERMES_OWNER_EMAIL", "owner-demote@example.test")
    db_mod._execute("DELETE FROM users")
    db_mod._execute("DELETE FROM app_settings WHERE key = ?", (_MIGRATION_FLAG,))
    migrate_user_roles()
    token = create_session()
    principal = principal_from_token(token)
    assert check_rbac_permission(token, "admin") is True
    ensure_user("keeper-session", role="admin")
    set_role(principal.subject, "viewer", actor="cli")
    reset_in_memory_auth_state(token)
    assert get_user_roles(token) == ["viewer"]
    assert check_rbac_permission(token, "admin") is False


def test_db_demotion_applies_within_cache_bound(monkeypatch):
    ensure_user("demote-me", role="editor", email="demote@example.test")
    monkeypatch.setenv("JWT_SECRET", _JWT_SECRET)
    now = int(time.time())
    token = _sign_jwt({"sub": "demote-me", "exp": now + 3600}, _JWT_SECRET)
    assert _post_upload(token, "before.csv").status_code == 200

    from backend.database import set_user_role

    set_user_role("demote-me", "viewer")
    clock = {"t": time.time()}
    monkeypatch.setattr("backend.auth.time.time", lambda: clock["t"])
    clock["t"] += ROLE_CACHE_TTL_S + 0.01
    assert get_user_roles(token) == ["viewer"]
    assert _post_upload(token, "after.csv").status_code == 403


def test_revoked_session_is_denied():
    token = create_session()
    destroy_session(token)
    reset_in_memory_auth_state(token)
    assert check_rbac_permission(token, "viewer") is False
    assert _client(token).get("/api/config").status_code == 401


def test_role_lookup_fail_closed_when_db_down():
    from backend.database import DatabaseUnavailable

    token = create_session()
    assert check_rbac_permission(token, "admin") is True
    reset_in_memory_auth_state(token)
    with patch("backend.database.get_user", side_effect=RuntimeError("db down")):
        with pytest.raises(DatabaseUnavailable):
            get_user_roles(token)
        with pytest.raises(DatabaseUnavailable):
            check_rbac_permission(token, "viewer")
        resp = _post_upload(token)
        assert resp.status_code == 503, resp.text
        assert resp.json().get("detail") == "database unavailable"
        assert "role" not in resp.text.lower()


def test_otp_owner_approve_reject_chain_has_no_raw_email(monkeypatch, tmp_path):
    from backend.auth import _MIGRATION_FLAG, mask_email, migrate_user_roles
    from backend import database as db_mod
    from backend.decision_log import export_zip, history, verify as verify_chain
    from backend.governance import ApprovalQueue

    owner = "owner-otp-chain@example.test"
    monkeypatch.setenv("HERMES_OWNER_EMAIL", owner)
    db_mod._execute("DELETE FROM users")
    db_mod._execute("DELETE FROM app_settings WHERE key = ?", (_MIGRATION_FLAG,))
    migrate_user_roles()
    token = create_session()
    principal = principal_from_token(token)
    assert principal.subject == owner
    assert check_rbac_permission(token, "admin") is True

    approve_id = ApprovalQueue.request_approval(
        "otp-agent", "execute_command", {"command": "echo approve"}
    )
    reject_id = ApprovalQueue.request_approval(
        "otp-agent", "execute_command", {"command": "echo reject"}
    )
    client = _client(token)
    approved = client.post(
        f"/api/governance/approvals/{approve_id}/resolve",
        json={"decision": "APPROVED", "resolver_note": "ok"},
    )
    rejected = client.post(
        f"/api/governance/approvals/{reject_id}/resolve",
        json={"decision": "REJECTED", "resolver_note": "no"},
    )
    assert approved.status_code == 200
    assert rejected.status_code == 200

    rows = db_mod._execute("SELECT * FROM approval_decisions")
    blob = " ".join("" if col is None else str(col) for row in rows for col in row)
    assert owner not in blob
    masked = mask_email(owner)
    assert masked in blob
    approve_row = next(r for r in history(approve_id) if r["event"] == "APPROVED")
    reject_row = next(r for r in history(reject_id) if r["event"] == "REJECTED")
    assert approve_row["actor_subject"] == masked
    assert reject_row["actor_subject"] == masked
    assert approve_row["actor_subject"] != principal.subject
    detail = ApprovalQueue.get_detail(approve_id)
    assert detail is not None
    assert detail["approver"] == masked
    result = verify_chain()
    assert result.ok, result.error
    body, filename = export_zip()
    packed = zipfile.ZipFile(io.BytesIO(body))
    dumped = packed.read("decisions.jsonl").decode() + packed.read("manifest.json").decode()
    assert owner not in dumped
    archive = tmp_path / filename
    archive.write_bytes(body)
    verified = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).resolve().parents[2] / "scripts" / "verify_decision_log.py"),
            str(archive),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert verified.returncode == 0, verified.stderr
