"""Role checks on mutating endpoints: below-role is 403 with no side effect."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.auth import create_session, ensure_user
from backend.evidence import build_bundle
from backend.governance import ApprovalQueue
from backend.main import app

_JWT_SECRET = "rbac-write-endpoints-test-secret"
_MCP_CONFIG = (Path(__file__).resolve().parents[1] / "data" / "mcp_config.json").resolve()
_ENV_KEY = "HERMES_RBAC_WRITE_TEST_ENV"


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


def _mcp_snapshot() -> bytes | None:
    if not _MCP_CONFIG.is_file():
        return None
    return _MCP_CONFIG.read_bytes()


def _mcp_restore(before: bytes | None) -> None:
    if before is None:
        if _MCP_CONFIG.is_file():
            _MCP_CONFIG.unlink()
        return
    _MCP_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    _MCP_CONFIG.write_bytes(before)


def _mcp_payload(name: str = "rbac-probe") -> dict:
    return {"name": name, "command": "true", "args": [], "env": {}}


# ── MCP servers ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("method,path_suffix", [("POST", ""), ("DELETE", "/rbac-probe")])
def test_mcp_servers_unauthenticated_is_401(method: str, path_suffix: str) -> None:
    before = _mcp_snapshot()
    try:
        response = _client().request(method, f"/api/mcp/servers{path_suffix}", json=_mcp_payload())
        assert response.status_code == 401
        assert _mcp_snapshot() == before
    finally:
        _mcp_restore(before)


@pytest.mark.parametrize("role", ["viewer", "operator", "editor"])
def test_mcp_servers_post_non_admin_is_403_and_does_not_write(role: str, monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for(role, monkeypatch)
    before = _mcp_snapshot()
    try:
        with patch("backend.mcp_client.MCPServerClient.start", return_value=None):
            response = _client(token).post("/api/mcp/servers", json=_mcp_payload())
        assert response.status_code == 403
        assert _mcp_snapshot() == before
    finally:
        _mcp_restore(before)


@pytest.mark.parametrize("role", ["viewer", "operator", "editor"])
def test_mcp_servers_delete_non_admin_is_403_and_does_not_write(role: str, monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for(role, monkeypatch)
    before = _mcp_snapshot()
    try:
        response = _client(token).delete("/api/mcp/servers/rbac-probe")
        assert response.status_code == 403
        assert _mcp_snapshot() == before
    finally:
        _mcp_restore(before)


def test_mcp_servers_admin_jwt_can_add_and_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for("admin", monkeypatch)
    before = _mcp_snapshot()
    name = "rbac-admin-ok"
    try:
        with patch("backend.mcp_client.MCPServerClient.start", return_value=None):
            created = _client(token).post("/api/mcp/servers", json=_mcp_payload(name))
        assert created.status_code == 200
        stored = json.loads(_MCP_CONFIG.read_text())
        assert name in stored.get("mcpServers", {})

        deleted = _client(token).delete(f"/api/mcp/servers/{name}")
        assert deleted.status_code == 200
        stored = json.loads(_MCP_CONFIG.read_text()) if _MCP_CONFIG.is_file() else {}
        assert name not in stored.get("mcpServers", {})
    finally:
        _mcp_restore(before)


def test_mcp_servers_local_admin_session_still_works() -> None:
    token = create_session()
    before = _mcp_snapshot()
    name = "rbac-otp-ok"
    try:
        with patch("backend.mcp_client.MCPServerClient.start", return_value=None):
            created = _client(token).post("/api/mcp/servers", json=_mcp_payload(name))
        assert created.status_code == 200
        stored = json.loads(_MCP_CONFIG.read_text())
        assert name in stored.get("mcpServers", {})
    finally:
        _mcp_restore(before)


# ── Runtime env ──────────────────────────────────────────────────────────────


def test_settings_env_unauthenticated_is_401(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_ENV_KEY, raising=False)
    response = _client().post("/api/settings/env", json={"key": _ENV_KEY, "value": "nope"})
    assert response.status_code == 401
    assert os.environ.get(_ENV_KEY) is None


@pytest.mark.parametrize("role", ["viewer", "operator", "editor"])
def test_settings_env_non_admin_is_403_and_does_not_set(role: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_ENV_KEY, raising=False)
    token = _jwt_for(role, monkeypatch)
    response = _client(token).post("/api/settings/env", json={"key": _ENV_KEY, "value": "nope"})
    assert response.status_code == 403
    assert os.environ.get(_ENV_KEY) is None


def test_settings_env_admin_jwt_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_ENV_KEY, raising=False)
    token = _jwt_for("admin", monkeypatch)
    try:
        response = _client(token).post("/api/settings/env", json={"key": _ENV_KEY, "value": "ok"})
        assert response.status_code == 200
        assert os.environ.get(_ENV_KEY) == "ok"
    finally:
        monkeypatch.delenv(_ENV_KEY, raising=False)


def test_settings_env_local_admin_session_still_works(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_ENV_KEY, raising=False)
    token = create_session()
    try:
        response = _client(token).post("/api/settings/env", json={"key": _ENV_KEY, "value": "otp-ok"})
        assert response.status_code == 200
        assert os.environ.get(_ENV_KEY) == "otp-ok"
    finally:
        monkeypatch.delenv(_ENV_KEY, raising=False)


# ── Approval resolve ─────────────────────────────────────────────────────────


def _pending_approval() -> int:
    bundle = build_bundle("rbac_agent", "execute_command", {"cmd": "true"}, None)
    return ApprovalQueue.request_approval(
        "rbac_agent",
        "execute_command",
        {"cmd": "true"},
        bundle=bundle,
    )


def test_approval_resolve_unauthenticated_is_401() -> None:
    req_id = _pending_approval()
    response = _client().post(
        f"/api/governance/approvals/{req_id}/resolve",
        json={"decision": "APPROVED", "resolver_note": "nope"},
    )
    assert response.status_code == 401
    assert ApprovalQueue.get_status(req_id) == "PENDING"


@pytest.mark.parametrize("role", ["viewer", "operator", "editor"])
def test_approval_resolve_non_admin_is_403_and_stays_pending(role: str, monkeypatch: pytest.MonkeyPatch) -> None:
    req_id = _pending_approval()
    token = _jwt_for(role, monkeypatch)
    response = _client(token).post(
        f"/api/governance/approvals/{req_id}/resolve",
        json={"decision": "APPROVED", "resolver_note": "nope"},
    )
    assert response.status_code == 403
    assert ApprovalQueue.get_status(req_id) == "PENDING"


def test_approval_resolve_admin_jwt_succeeds_and_keeps_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    req_id = _pending_approval()
    token = _jwt_for("admin", monkeypatch)
    response = _client(token).post(
        f"/api/governance/approvals/{req_id}/resolve",
        json={"decision": "APPROVED", "resolver_note": "ok"},
    )
    assert response.status_code == 200
    assert ApprovalQueue.get_status(req_id) == "APPROVED"
    detail = ApprovalQueue.get_detail(req_id)
    assert detail is not None
    assert detail["approver"] == "user-admin"


def test_approval_resolve_local_admin_session_still_works() -> None:
    req_id = _pending_approval()
    token = create_session()
    response = _client(token).post(
        f"/api/governance/approvals/{req_id}/resolve",
        json={"decision": "REJECTED", "resolver_note": "otp"},
    )
    assert response.status_code == 200
    assert ApprovalQueue.get_status(req_id) == "REJECTED"
    detail = ApprovalQueue.get_detail(req_id)
    assert detail is not None
    assert detail["approver"] == "local-admin"


# ── Documents ────────────────────────────────────────────────────────────────


def test_documents_unauthenticated_is_401() -> None:
    with patch("backend.rag.index_document") as index, patch("backend.rag.delete_document") as delete:
        created = _client().post("/api/documents", json={"title": "t", "content": "c"})
        deleted = _client().delete("/api/documents/missing")
    assert created.status_code == 401
    assert deleted.status_code == 401
    index.assert_not_called()
    delete.assert_not_called()


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_documents_post_below_editor_is_403_and_does_not_index(role: str, monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for(role, monkeypatch)
    with patch("backend.rag.index_document") as index:
        response = _client(token).post("/api/documents", json={"title": "t", "content": "c"})
    assert response.status_code == 403
    index.assert_not_called()


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_documents_delete_below_editor_is_403_and_does_not_delete(role: str, monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for(role, monkeypatch)
    with patch("backend.rag.delete_document") as delete:
        response = _client(token).delete("/api/documents/doc-1")
    assert response.status_code == 403
    delete.assert_not_called()


@pytest.mark.parametrize("role", ["editor", "admin"])
def test_documents_editor_or_admin_jwt_can_create_and_delete(role: str, monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for(role, monkeypatch)
    with patch("backend.rag.index_document", return_value=True) as index:
        created = _client(token).post("/api/documents", json={"title": "t", "content": "c"})
    assert created.status_code == 200
    index.assert_called_once()
    doc_id = created.json()["doc_id"]
    with patch("backend.rag.delete_document", return_value=True) as delete:
        deleted = _client(token).delete(f"/api/documents/{doc_id}")
    assert deleted.status_code == 200
    delete.assert_called_once_with(doc_id)


def test_documents_local_admin_session_still_works() -> None:
    token = create_session()
    with patch("backend.rag.index_document", return_value=True) as index:
        created = _client(token).post("/api/documents", json={"title": "otp", "content": "c"})
    assert created.status_code == 200
    index.assert_called_once()


# ── Obsidian ─────────────────────────────────────────────────────────────────


def test_obsidian_unauthenticated_is_401() -> None:
    with (
        patch("backend.tools.create_obsidian_note") as create,
        patch("backend.obsidian.delete_note") as delete,
        patch("backend.obsidian.sync_vault_to_rag") as sync,
    ):
        created = _client().post("/api/obsidian/notes", json={"title": "t", "content": "c"})
        deleted = _client().delete("/api/obsidian/note", params={"path": "t.md"})
        synced = _client().post("/api/obsidian/sync")
    assert created.status_code == 401
    assert deleted.status_code == 401
    assert synced.status_code == 401
    create.assert_not_called()
    delete.assert_not_called()
    sync.assert_not_called()


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_obsidian_writes_below_editor_are_403_without_side_effects(role: str, monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for(role, monkeypatch)
    with (
        patch(
            "backend.tools.create_obsidian_note",
            return_value=json.dumps({"status": "created", "path": "t.md"}),
        ) as create,
        patch("backend.obsidian.delete_note", return_value=True) as delete,
        patch("backend.obsidian.sync_vault_to_rag", return_value={"indexed": 0}) as sync,
        patch("backend.rag.delete_document", return_value=True) as rag_delete,
    ):
        created = _client(token).post("/api/obsidian/notes", json={"title": "t", "content": "c"})
        deleted = _client(token).delete("/api/obsidian/note", params={"path": "t.md"})
        synced = _client(token).post("/api/obsidian/sync")
    assert created.status_code == 403
    assert deleted.status_code == 403
    assert synced.status_code == 403
    create.assert_not_called()
    delete.assert_not_called()
    sync.assert_not_called()
    rag_delete.assert_not_called()


@pytest.mark.parametrize("role", ["editor", "admin"])
def test_obsidian_editor_or_admin_jwt_can_write(role: str, monkeypatch: pytest.MonkeyPatch) -> None:
    token = _jwt_for(role, monkeypatch)
    with patch(
        "backend.tools.create_obsidian_note",
        return_value=json.dumps({"status": "created", "path": "SYNAPSE/t.md"}),
    ) as create:
        created = _client(token).post("/api/obsidian/notes", json={"title": "t", "content": "c"})
    assert created.status_code == 200
    create.assert_called_once()

    with (
        patch("backend.obsidian.delete_note", return_value=True) as delete,
        patch("backend.rag.delete_document", return_value=True),
    ):
        deleted = _client(token).delete("/api/obsidian/note", params={"path": "SYNAPSE/t.md"})
    assert deleted.status_code == 200
    delete.assert_called_once()

    with patch("backend.obsidian.sync_vault_to_rag", return_value={"indexed": 0, "message": "ok"}) as sync:
        synced = _client(token).post("/api/obsidian/sync")
    assert synced.status_code == 200
    sync.assert_called_once()


def test_obsidian_local_admin_session_still_works() -> None:
    token = create_session()
    with patch("backend.obsidian.sync_vault_to_rag", return_value={"indexed": 0, "message": "ok"}) as sync:
        synced = _client(token).post("/api/obsidian/sync")
    assert synced.status_code == 200
    sync.assert_called_once()
