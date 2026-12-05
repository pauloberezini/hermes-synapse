"""Remaining mutating routes: role checks before writes, plus a route inventory.

Inventory detection: walk FastAPI app.routes for POST/PUT/PATCH/DELETE, require
an AST call to check_rbac_permission (or _require_rbac_role) with the mapped
role, and send a viewer JWT that must get 403. Allowlisted login/hook/webhook
routes are excluded, each with a comment.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import hmac
import inspect
import io
import json
import re
import textwrap
import time
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from backend.agent import agent_instance
from backend.auth import create_session, ensure_user
from backend.main import app

_JWT_SECRET = "rbac-remaining-write-test-secret"

# ── Allowlist: mutating HTTP routes that must stay without a role check ───────
# Keys are (METHOD, FastAPI path template). Values are why they are not gated.
RBAC_WRITE_ALLOWLIST: dict[tuple[str, str], str] = {
    ("POST", "/api/auth/request-code"): "OTP login start; no session exists yet",
    ("POST", "/api/auth/verify-code"): "OTP login verify; issues the session",
    ("POST", "/api/auth/logout"): "session teardown; authenticated but not a role decision",
    ("POST", "/api/gateway/pre-tool"): "HERMES_GATEWAY_TOKEN hook; not session/JWT/RBAC",
    ("POST", "/api/marketplace/stripe/webhook"): "Stripe signature-verified webhook",
}

# Role required by check_rbac_permission for every other mutating route.
GATED_WRITE_ROLES: dict[tuple[str, str], str] = {
    # Already gated on main (#55, #56) — inventory must keep covering them.
    ("POST", "/api/documents"): "editor",
    ("DELETE", "/api/documents/{doc_id}"): "editor",
    ("POST", "/api/upload"): "editor",
    ("POST", "/api/governance/approvals/{request_id}/resolve"): "admin",
    ("POST", "/api/governance/audit/key"): "admin",
    ("POST", "/api/settings/env"): "admin",
    ("POST", "/api/mcp/servers"): "admin",
    ("DELETE", "/api/mcp/servers/{name}"): "admin",
    ("POST", "/api/obsidian/sync"): "editor",
    ("POST", "/api/obsidian/notes"): "editor",
    ("DELETE", "/api/obsidian/note"): "editor",
    ("PUT", "/api/users/{user_id}/role"): "admin",
    # Admin: config, agent control, marketplace, mesh, activity purge.
    ("POST", "/api/config"): "admin",
    ("POST", "/api/settings"): "admin",
    ("POST", "/api/mesh/peers/register"): "admin",
    ("POST", "/api/mesh/dispatch"): "admin",
    ("POST", "/api/marketplace/register"): "admin",
    ("POST", "/api/marketplace/skills/{skill_id}/install"): "admin",
    ("POST", "/api/marketplace/skills/{skill_id}/uninstall"): "admin",
    ("POST", "/api/marketplace/skills/{skill_id}/configure"): "admin",
    ("POST", "/api/marketplace/skills/{skill_id}/checkout"): "admin",
    ("POST", "/api/marketplace/skills/{skill_id}/verify"): "admin",
    ("POST", "/api/marketplace/developer/onboard"): "admin",
    ("POST", "/api/subagents"): "admin",
    ("POST", "/api/subagents/positions"): "admin",
    ("POST", "/api/subagents/{subagent_id}/confirm"): "admin",
    ("DELETE", "/api/subagents/{subagent_id}"): "admin",
    ("POST", "/api/subagents/presets/{preset_id}/load"): "admin",
    ("DELETE", "/api/activity/logs"): "admin",
    # Editor: content, tasks, timers, RSS, history, distill, alerts, PDF parse.
    ("POST", "/api/parse-pdf"): "editor",
    ("DELETE", "/api/reminders/{reminder_id}"): "editor",
    ("POST", "/api/timers"): "editor",
    ("DELETE", "/api/timers/{timer_id}"): "editor",
    ("PUT", "/api/timers/{timer_id}"): "editor",
    ("POST", "/api/timers/{timer_id}/run"): "editor",
    ("POST", "/api/timers/{timer_id}/pause"): "editor",
    ("POST", "/api/timers/{timer_id}/resume"): "editor",
    ("POST", "/api/timers/{timer_id}/restart"): "editor",
    ("POST", "/api/rss/nodes"): "editor",
    ("PUT", "/api/rss/nodes/{node_id}"): "editor",
    ("POST", "/api/rss/nodes/positions"): "editor",
    ("DELETE", "/api/rss/nodes/{node_id}"): "editor",
    ("POST", "/api/rss/nodes/{node_id}/fetch"): "editor",
    ("POST", "/api/governance/budget/{session_id}"): "editor",
    ("POST", "/api/tasks"): "editor",
    ("POST", "/api/tasks/{task_id}/checkout"): "editor",
    ("POST", "/api/tasks/{task_id}/pulse"): "editor",
    ("PUT", "/api/tasks/{task_id}"): "editor",
    ("DELETE", "/api/tasks/{task_id}"): "editor",
    ("POST", "/api/skills/distill/auto"): "editor",
    ("POST", "/api/skills/distill/{log_id}"): "editor",
    ("POST", "/api/market/alerts"): "editor",
    ("DELETE", "/api/market/alerts/{alert_id}"): "editor",
    ("POST", "/api/history/{session_id}/agent"): "editor",
    ("DELETE", "/api/history/{chat_id}"): "editor",
    ("POST", "/api/history/{session_id}/archive"): "editor",
    ("POST", "/api/history/{session_id}/fork"): "editor",
    ("POST", "/api/history/{session_id}/rename"): "editor",
}

_RBAC_CALL_NAMES = {"check_rbac_permission", "_require_rbac_role"}
_MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
_PATH_PARAM_RE = re.compile(r"\{([^}]+)\}")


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


def _jwt_for(role: str, monkeypatch: pytest.MonkeyPatch, sub: str | None = None) -> str:
    monkeypatch.setenv("JWT_SECRET", _JWT_SECRET)
    sub = sub or f"user-{role}"
    ensure_user(sub, role=role, email=f"{sub}@example.test")
    now = int(time.time())
    return _sign_jwt(
        {"sub": sub, "roles": [role], "exp": now + 3600},
        _JWT_SECRET,
    )


def _client(token: str | None = None) -> TestClient:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return TestClient(app, headers=headers)


def _iter_routes(routes):
    # FastAPI >= 0.165.1 wraps include_router as _IncludedRouter; walk original_router.
    for route in routes:
        nested = getattr(route, "original_router", None)
        if nested is not None and hasattr(nested, "routes"):
            yield from _iter_routes(nested.routes)
            continue
        yield route


def _mutating_api_routes() -> list[tuple[str, str, Any]]:
    found: list[tuple[str, str, Any]] = []
    for route in _iter_routes(app.routes):
        if not isinstance(route, APIRoute):
            continue
        for method in sorted((route.methods or set()) & _MUTATING):
            found.append((method, route.path, route.endpoint))
    return found


def _role_from_endpoint(endpoint: Any) -> str | None:
    try:
        src = textwrap.dedent(inspect.getsource(endpoint))
    except OSError:
        return None
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return "check_rbac_permission" if "check_rbac_permission" in src else None
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            name = func.id
        elif isinstance(func, ast.Attribute):
            name = func.attr
        else:
            continue
        if name not in _RBAC_CALL_NAMES:
            continue
        if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
            return node.args[1].value
        for kw in node.keywords:
            if kw.arg in {"required_role", "role"} and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                return kw.value.value
    return None


def _concrete_path(path: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in {"task_id", "request_id", "log_id"}:
            return "1"
        return "rbac-probe"

    return _PATH_PARAM_RE.sub(_repl, path)


def _request_kwargs(method: str, path: str) -> dict[str, Any]:
    json_body: dict[str, Any] | None = None
    files = None
    params = None
    if path == "/api/config":
        json_body = {"system_prompt": "rbac-should-not-land"}
    elif path == "/api/settings":
        json_body = {"language": "he"}
    elif path == "/api/documents":
        json_body = {"title": "t", "content": "c"}
    elif path == "/api/upload":
        files = {"file": ("x.txt", io.BytesIO(b"hi"), "text/plain")}
    elif path == "/api/parse-pdf":
        files = {"file": ("x.pdf", io.BytesIO(b"%PDF-1.4\n"), "application/pdf")}
    elif path == "/api/timers" or (method == "PUT" and path.startswith("/api/timers/")):
        json_body = {
            "type": "one-shot",
            "label": "rbac",
            "agent_id": "jarvis",
            "prompt": "hi",
            "duration_seconds": 60,
        }
    elif path == "/api/subagents":
        json_body = {"id": "rbacprobe", "name": "n", "system_prompt": "s", "model": "m"}
    elif path == "/api/subagents/positions":
        json_body = {"positions": [{"id": "x", "x": 1, "y": 1}]}
    elif path == "/api/rss/nodes":
        json_body = {"id": "rbacprobe", "name": "n"}
    elif method == "PUT" and path.startswith("/api/rss/nodes/"):
        json_body = {"name": "n"}
    elif path == "/api/rss/nodes/positions":
        json_body = {"positions": [{"id": "x", "x": 1, "y": 1}]}
    elif path.endswith("/resolve"):
        json_body = {"decision": "REJECTED", "resolver_note": "nope"}
    elif "/governance/budget/" in path:
        json_body = {"daily_budget_usd": 1.0, "monthly_budget_usd": 2.0}
    elif path == "/api/tasks":
        json_body = {"title": "t"}
    elif path.endswith("/checkout") and "/tasks/" in path:
        json_body = {"agent_id": "a"}
    elif method == "PUT" and path.startswith("/api/tasks/"):
        json_body = {"title": "t"}
    elif path == "/api/marketplace/register":
        json_body = {"name": "n", "display_name": "d", "description": "d"}
    elif path.endswith("/configure"):
        json_body = {"KEY": "v"}
    elif path.endswith("/verify"):
        json_body = {}
    elif path == "/api/settings/env":
        json_body = {"key": "HERMES_RBAC_INV", "value": "x"}
    elif path == "/api/mesh/peers/register":
        json_body = {
            "node_id": "rbac-probe",
            "endpoint_url": "http://127.0.0.1:9",
            "display_name": "n",
        }
    elif path == "/api/mesh/dispatch":
        json_body = {
            "task_id": "t",
            "requester_node_id": "a",
            "target_node_id": "b",
            "action": "x",
        }
    elif path == "/api/market/alerts":
        json_body = {"symbol": "btc", "target_price": 1.0, "condition": "above"}
    elif path.endswith("/agent"):
        json_body = {"agent_id": "jarvis"}
    elif path.endswith("/rename"):
        json_body = {"title": "t"}
    elif path == "/api/obsidian/notes":
        json_body = {"title": "t", "content": "c"}
    elif path == "/api/obsidian/note":
        params = {"path": "t.md"}
    elif path == "/api/mcp/servers":
        json_body = {"name": "rbac-probe", "command": "true", "args": [], "env": {}}
    elif method == "PUT" and "/users/" in path and path.endswith("/role"):
        json_body = {"role": "viewer"}
    kwargs: dict[str, Any] = {}
    if json_body is not None:
        kwargs["json"] = json_body
    if files is not None:
        kwargs["files"] = files
    if params is not None:
        kwargs["params"] = params
    return kwargs


# ── Inventory ─────────────────────────────────────────────────────────────────


def test_mutating_routes_are_classified():
    found = {(m, p) for m, p, _ in _mutating_api_routes()}
    expected = set(GATED_WRITE_ROLES) | set(RBAC_WRITE_ALLOWLIST)
    missing = found - expected
    stale = expected - found
    assert not missing, f"unclassified mutating routes: {sorted(missing)}"
    assert not stale, f"inventory entries with no matching route: {sorted(stale)}"
    overlap = set(GATED_WRITE_ROLES) & set(RBAC_WRITE_ALLOWLIST)
    assert not overlap, f"route in both gated map and allowlist: {sorted(overlap)}"


def test_gated_mutating_routes_call_check_rbac_permission_with_mapped_role():
    failures: list[str] = []
    for method, path, endpoint in _mutating_api_routes():
        key = (method, path)
        if key in RBAC_WRITE_ALLOWLIST:
            continue
        expected = GATED_WRITE_ROLES.get(key)
        actual = _role_from_endpoint(endpoint)
        if actual != expected:
            failures.append(f"{method} {path}: expected {expected!r}, found {actual!r}")
    assert not failures, "role-check mismatch:\n" + "\n".join(failures)


def test_viewer_jwt_is_403_on_every_gated_mutating_route(monkeypatch: pytest.MonkeyPatch):
    from backend.database import set_setting

    token = _jwt_for("viewer", monkeypatch)
    client = _client(token)
    original_prompt = agent_instance.system_prompt
    original_model = agent_instance.model
    failures: list[str] = []
    try:
        for method, path, _endpoint in _mutating_api_routes():
            if (method, path) in RBAC_WRITE_ALLOWLIST:
                continue
            concrete = _concrete_path(path)
            response = client.request(method, concrete, **_request_kwargs(method, path))
            if response.status_code != 403:
                failures.append(f"{method} {concrete}: {response.status_code} {response.text[:180]}")
    finally:
        agent_instance.system_prompt = original_prompt
        agent_instance.model = original_model
        set_setting("language", "en")
    assert not failures, "viewer must get 403 on gated writes:\n" + "\n".join(failures)


def test_allowlisted_mutating_routes_are_not_role_gated():
    """Allowlisted routes must not call check_rbac_permission. Their 401/400/403
    come from OTP, gateway token/bind, or Stripe signatures — not RBAC roles.
    """
    for method, path, endpoint in _mutating_api_routes():
        if (method, path) not in RBAC_WRITE_ALLOWLIST:
            continue
        assert (method, path) in RBAC_WRITE_ALLOWLIST
        assert _role_from_endpoint(endpoint) is None, f"{method} {path} should not call check_rbac_permission"


# ── Config / settings (admin) ─────────────────────────────────────────────────


def test_config_post_editor_is_403_and_does_not_write(monkeypatch: pytest.MonkeyPatch):
    token = _jwt_for("editor", monkeypatch)
    original_prompt = agent_instance.system_prompt
    original_model = agent_instance.model
    response = _client(token).post("/api/config", json={"system_prompt": "nope", "model": "nope-model"})
    assert response.status_code == 403
    assert agent_instance.system_prompt == original_prompt
    assert agent_instance.model == original_model


def test_config_post_admin_jwt_succeeds(monkeypatch: pytest.MonkeyPatch):
    token = _jwt_for("admin", monkeypatch)
    original_prompt = agent_instance.system_prompt
    original_model = agent_instance.model
    try:
        response = _client(token).post("/api/config", json={"system_prompt": "rbac-admin-ok"})
        assert response.status_code == 200
        assert agent_instance.system_prompt == "rbac-admin-ok"
    finally:
        agent_instance.system_prompt = original_prompt
        agent_instance.model = original_model


def test_settings_post_editor_is_403_and_does_not_write(monkeypatch: pytest.MonkeyPatch):
    from backend.database import get_setting, set_setting

    set_setting("language", "en")
    token = _jwt_for("editor", monkeypatch)
    response = _client(token).post("/api/settings", json={"language": "he"})
    assert response.status_code == 403
    assert get_setting("language") == "en"


def test_settings_post_admin_jwt_succeeds(monkeypatch: pytest.MonkeyPatch):
    from backend.database import get_setting, set_setting

    set_setting("language", "en")
    token = _jwt_for("admin", monkeypatch)
    try:
        response = _client(token).post("/api/settings", json={"language": "de"})
        assert response.status_code == 200
        assert get_setting("language") == "de"
    finally:
        set_setting("language", "en")


# ── Mesh (admin) ──────────────────────────────────────────────────────────────


def test_mesh_writes_editor_is_403_and_does_not_write(monkeypatch: pytest.MonkeyPatch):
    from backend.mesh import get_mesh_router

    token = _jwt_for("editor", monkeypatch)
    before = [p.node_id for p in get_mesh_router().list_peers(active_only=False)]
    with patch("backend.mesh.AgentMeshRouter.register_peer") as register, patch(
        "backend.mesh.AgentMeshRouter.dispatch_mesh_task"
    ) as dispatch:
        reg = _client(token).post(
            "/api/mesh/peers/register",
            json={"node_id": "rbac-nope", "endpoint_url": "http://127.0.0.1:9", "display_name": "n"},
        )
        disp = _client(token).post(
            "/api/mesh/dispatch",
            json={"task_id": "t", "requester_node_id": "a", "target_node_id": "b", "action": "x"},
        )
    assert reg.status_code == 403
    assert disp.status_code == 403
    register.assert_not_called()
    dispatch.assert_not_called()
    after = [p.node_id for p in get_mesh_router().list_peers(active_only=False)]
    assert after == before
    assert "rbac-nope" not in after


def test_mesh_writes_admin_jwt_succeeds(monkeypatch: pytest.MonkeyPatch):
    token = _jwt_for("admin", monkeypatch)
    with patch("backend.mesh.AgentMeshRouter.register_peer", return_value=None) as register:
        from backend.mesh import MeshPeerManifest

        register.side_effect = lambda peer: peer if isinstance(peer, MeshPeerManifest) else MeshPeerManifest(**peer)
        response = _client(token).post(
            "/api/mesh/peers/register",
            json={"node_id": "rbac-admin", "endpoint_url": "http://127.0.0.1:9", "display_name": "n"},
        )
    assert response.status_code == 200
    register.assert_called_once()
    with patch("backend.mesh.AgentMeshRouter.dispatch_mesh_task", return_value={"status": "dispatched"}) as dispatch:
        response = _client(token).post(
            "/api/mesh/dispatch",
            json={"task_id": "t", "requester_node_id": "a", "target_node_id": "b", "action": "x"},
        )
    assert response.status_code == 200
    dispatch.assert_called_once()


# ── Marketplace (admin) ───────────────────────────────────────────────────────


def test_marketplace_writes_editor_is_403_and_does_not_write(monkeypatch: pytest.MonkeyPatch):
    token = _jwt_for("editor", monkeypatch)
    with (
        patch("backend.marketplace.lifecycle.LifecycleManager.upsert_skill") as upsert,
        patch("backend.marketplace.lifecycle.LifecycleManager.install_skill") as install,
        patch("backend.marketplace.lifecycle.LifecycleManager.uninstall_skill") as uninstall,
        patch("backend.marketplace.lifecycle.LifecycleManager.save_skill_config") as configure,
        patch("backend.marketplace.billing_adapter.get_billing_adapter") as billing,
        patch("backend.database.db_set_developer_stripe_account") as onboard_db,
    ):
        client = _client(token)
        statuses = [
            client.post(
                "/api/marketplace/register",
                json={"name": "rbac_nope", "display_name": "n", "description": "d"},
            ).status_code,
            client.post("/api/marketplace/skills/rbac_nope/install").status_code,
            client.post("/api/marketplace/skills/rbac_nope/uninstall").status_code,
            client.post("/api/marketplace/skills/rbac_nope/configure", json={"K": "v"}).status_code,
            client.post("/api/marketplace/skills/rbac_nope/checkout").status_code,
            client.post("/api/marketplace/skills/rbac_nope/verify", json={}).status_code,
            client.post("/api/marketplace/developer/onboard").status_code,
        ]
    assert statuses == [403] * 7
    upsert.assert_not_called()
    install.assert_not_called()
    uninstall.assert_not_called()
    configure.assert_not_called()
    billing.assert_not_called()
    onboard_db.assert_not_called()


def test_marketplace_writes_admin_jwt_succeeds(monkeypatch: pytest.MonkeyPatch):
    token = _jwt_for("admin", monkeypatch)
    client = _client(token)
    created = client.post(
        "/api/marketplace/register",
        json={"name": "rbac_ok", "display_name": "n", "description": "d", "tools": ["t"]},
    )
    assert created.status_code == 200
    with patch("backend.marketplace.lifecycle.LifecycleManager.install_skill", return_value={"id": "rbac_ok"}):
        assert client.post("/api/marketplace/skills/rbac_ok/install").status_code == 200
    with patch("backend.marketplace.lifecycle.LifecycleManager.save_skill_config", return_value={"status": "success"}):
        assert client.post("/api/marketplace/skills/rbac_ok/configure", json={"K": "v"}).status_code == 200
    with patch("backend.marketplace.lifecycle.LifecycleManager.uninstall_skill", return_value={"id": "rbac_ok"}):
        assert client.post("/api/marketplace/skills/rbac_ok/uninstall").status_code == 200
    class _FakeAdapter:
        async def create_checkout_session(self, **_kwargs):
            return {"status": "success"}

        async def check_entitlement(self, **_kwargs):
            return True

    with patch("backend.marketplace.billing_adapter.get_billing_adapter", return_value=_FakeAdapter()):
        assert client.post("/api/marketplace/skills/rbac_ok/checkout").status_code == 200
        assert client.post("/api/marketplace/skills/rbac_ok/verify", json={}).status_code == 200


# ── Subagents / presets (admin) ───────────────────────────────────────────────


def test_subagent_writes_editor_is_403_and_does_not_write(monkeypatch: pytest.MonkeyPatch):
    from backend.database import get_subagent, save_subagent, set_hire_status

    save_subagent("rbac_existing", "Existing", "prompt", "m")
    set_hire_status("rbac_existing", "pending")
    token = _jwt_for("editor", monkeypatch)
    client = _client(token)
    with (
        patch("backend.database.save_subagent") as save,
        patch("backend.database._rowcount") as rowcount,
        patch("backend.database.set_hire_status") as confirm,
        patch("backend.database.delete_subagent") as delete,
        patch("backend.presets.load_preset") as load,
    ):
        created = client.post(
            "/api/subagents",
            json={"id": "rbacnew", "name": "n", "system_prompt": "s", "model": "m"},
        )
        positions = client.post("/api/subagents/positions", json={"positions": [{"id": "rbac_existing", "x": 9, "y": 9}]})
        confirmed = client.post("/api/subagents/rbac_existing/confirm")
        deleted = client.delete("/api/subagents/rbac_existing")
        loaded = client.post("/api/subagents/presets/engineering_shop/load")
    assert [created.status_code, positions.status_code, confirmed.status_code, deleted.status_code, loaded.status_code] == [403] * 5
    save.assert_not_called()
    rowcount.assert_not_called()
    confirm.assert_not_called()
    delete.assert_not_called()
    load.assert_not_called()
    assert get_subagent("rbacnew") is None
    assert get_subagent("rbac_existing")["hire_status"] == "pending"


def test_subagent_writes_admin_jwt_succeeds(monkeypatch: pytest.MonkeyPatch):
    from backend.database import get_subagent

    token = _jwt_for("admin", monkeypatch)
    client = _client(token)
    created = client.post(
        "/api/subagents",
        json={"id": "rbacadmin", "name": "n", "system_prompt": "s", "model": "m"},
    )
    assert created.status_code == 200
    assert get_subagent("rbacadmin") is not None
    from backend.database import set_hire_status

    set_hire_status("rbacadmin", "pending")
    confirmed = client.post("/api/subagents/rbacadmin/confirm")
    assert confirmed.status_code == 200
    assert get_subagent("rbacadmin")["hire_status"] == "active"
    with patch("backend.presets.load_preset", return_value=True) as load:
        loaded = client.post("/api/subagents/presets/engineering_shop/load")
    assert loaded.status_code == 200
    load.assert_called_once_with("engineering_shop")
    deleted = client.delete("/api/subagents/rbacadmin")
    assert deleted.status_code == 200


# ── Activity logs (admin) ─────────────────────────────────────────────────────


def test_activity_logs_delete_editor_is_403_and_does_not_clear(monkeypatch: pytest.MonkeyPatch):
    from backend.activity_logger import ACTIVITY_LOGS, log_activity
    from backend.database import get_activity_logs

    ACTIVITY_LOGS.clear()
    log_activity("idle", "Test", "keep me", 0.0)
    token = _jwt_for("editor", monkeypatch)
    with patch("backend.database.clear_activity_logs") as clear:
        response = _client(token).delete("/api/activity/logs")
    assert response.status_code == 403
    clear.assert_not_called()
    assert get_activity_logs(10)
    assert ACTIVITY_LOGS


def test_activity_logs_delete_admin_jwt_succeeds(monkeypatch: pytest.MonkeyPatch):
    from backend.activity_logger import ACTIVITY_LOGS, log_activity
    from backend.database import get_activity_logs

    ACTIVITY_LOGS.clear()
    log_activity("idle", "Test", "wipe me", 0.0)
    token = _jwt_for("admin", monkeypatch)
    response = _client(token).delete("/api/activity/logs")
    assert response.status_code == 200
    assert get_activity_logs(10) == []
    assert list(ACTIVITY_LOGS) == []


# ── Timers / reminders (editor) ───────────────────────────────────────────────


def test_timer_and_reminder_writes_operator_is_403_and_does_not_write(monkeypatch: pytest.MonkeyPatch):
    from backend.scheduler import add_timer, cancel_timer_or_alarm, get_all_timers

    timer_id = add_timer("keep", 120, "dashboard")
    before_ids = {t["id"] for t in get_all_timers()}
    token = _jwt_for("operator", monkeypatch)
    client = _client(token)
    try:
        created = client.post(
            "/api/timers",
            json={"type": "one-shot", "label": "nope", "agent_id": "jarvis", "prompt": "x", "duration_seconds": 30},
        )
        updated = client.put(
            f"/api/timers/{timer_id}",
            json={"type": "one-shot", "label": "changed", "agent_id": "jarvis", "prompt": "x", "duration_seconds": 30},
        )
        ran = client.post(f"/api/timers/{timer_id}/run")
        paused = client.post(f"/api/timers/{timer_id}/pause")
        resumed = client.post(f"/api/timers/{timer_id}/resume")
        restarted = client.post(f"/api/timers/{timer_id}/restart")
        deleted = client.delete(f"/api/timers/{timer_id}")
        reminder = client.delete("/api/reminders/missing")
        assert [
            created.status_code,
            updated.status_code,
            ran.status_code,
            paused.status_code,
            resumed.status_code,
            restarted.status_code,
            deleted.status_code,
            reminder.status_code,
        ] == [403] * 8
        after_ids = {t["id"] for t in get_all_timers()}
        assert timer_id in after_ids
        assert after_ids == before_ids
        assert not any(t.get("label") == "nope" for t in get_all_timers())
    finally:
        cancel_timer_or_alarm(timer_id)


def test_timer_writes_editor_jwt_succeeds(monkeypatch: pytest.MonkeyPatch):
    from backend.scheduler import cancel_timer_or_alarm, get_all_timers

    token = _jwt_for("editor", monkeypatch)
    client = _client(token)
    created = client.post(
        "/api/timers",
        json={"type": "one-shot", "label": "rbac-ok", "agent_id": "jarvis", "prompt": "x", "duration_seconds": 45},
    )
    assert created.status_code == 200
    timer_id = created.json()["id"]
    try:
        assert any(t["id"] == timer_id for t in get_all_timers())
        paused = client.post(f"/api/timers/{timer_id}/pause")
        assert paused.status_code == 200
        deleted = client.delete(f"/api/timers/{timer_id}")
        assert deleted.status_code == 200
    finally:
        cancel_timer_or_alarm(timer_id)


# ── Tasks (editor) ────────────────────────────────────────────────────────────


def test_task_writes_operator_is_403_and_does_not_write(monkeypatch: pytest.MonkeyPatch):
    from backend.database import db_create_task, db_get_tasks

    task_id = db_create_task(title="keep", description="d")
    before = db_get_tasks()
    token = _jwt_for("operator", monkeypatch)
    client = _client(token)
    statuses = [
        client.post("/api/tasks", json={"title": "nope"}).status_code,
        client.post(f"/api/tasks/{task_id}/checkout", json={"agent_id": "a"}).status_code,
        client.post(f"/api/tasks/{task_id}/pulse").status_code,
        client.put(f"/api/tasks/{task_id}", json={"title": "changed"}).status_code,
        client.delete(f"/api/tasks/{task_id}").status_code,
    ]
    assert statuses == [403] * 5
    leftover = db_get_tasks()
    assert leftover == before
    assert any(t["id"] == task_id and t["title"] == "keep" for t in leftover)


def test_task_writes_editor_jwt_succeeds(monkeypatch: pytest.MonkeyPatch):
    from backend.database import db_get_tasks

    token = _jwt_for("editor", monkeypatch)
    client = _client(token)
    created = client.post("/api/tasks", json={"title": "rbac-ok"})
    assert created.status_code == 200
    task_id = created.json()["id"]
    updated = client.put(f"/api/tasks/{task_id}", json={"title": "rbac-ok-2"})
    assert updated.status_code == 200
    assert any(t["id"] == task_id and t["title"] == "rbac-ok-2" for t in db_get_tasks())
    deleted = client.delete(f"/api/tasks/{task_id}")
    assert deleted.status_code == 200


# ── RSS (editor) ──────────────────────────────────────────────────────────────


def test_rss_writes_operator_is_403_and_does_not_write(monkeypatch: pytest.MonkeyPatch):
    from backend.database import db_create_rss_node, db_get_rss_node

    db_create_rss_node(id="rbac_rss", name="keep")
    token = _jwt_for("operator", monkeypatch)
    client = _client(token)
    with (
        patch("backend.database.db_create_rss_node") as create,
        patch("backend.database.db_update_rss_node") as update,
        patch("backend.database.db_delete_rss_node") as delete,
        patch("backend.rss_service.fetch_and_save_node_rss") as fetch,
    ):
        statuses = [
            client.post("/api/rss/nodes", json={"id": "nope", "name": "n"}).status_code,
            client.put("/api/rss/nodes/rbac_rss", json={"name": "changed"}).status_code,
            client.post("/api/rss/nodes/positions", json={"positions": [{"id": "rbac_rss", "x": 1, "y": 1}]}).status_code,
            client.post("/api/rss/nodes/rbac_rss/fetch").status_code,
            client.delete("/api/rss/nodes/rbac_rss").status_code,
        ]
    assert statuses == [403] * 5
    create.assert_not_called()
    update.assert_not_called()
    delete.assert_not_called()
    fetch.assert_not_called()
    node = db_get_rss_node("rbac_rss")
    assert node is not None
    assert node["name"] == "keep"


def test_rss_writes_editor_jwt_succeeds(monkeypatch: pytest.MonkeyPatch):
    from backend.database import db_get_rss_node

    token = _jwt_for("editor", monkeypatch)
    client = _client(token)
    created = client.post("/api/rss/nodes", json={"id": "rbac_rss_ok", "name": "ok"})
    assert created.status_code == 200
    assert db_get_rss_node("rbac_rss_ok") is not None
    updated = client.put("/api/rss/nodes/rbac_rss_ok", json={"name": "ok2"})
    assert updated.status_code == 200
    assert db_get_rss_node("rbac_rss_ok")["name"] == "ok2"
    deleted = client.delete("/api/rss/nodes/rbac_rss_ok")
    assert deleted.status_code == 200


# ── Budget / distill / alerts / history / parse-pdf (editor) ──────────────────


def test_budget_operator_is_403_and_does_not_write(monkeypatch: pytest.MonkeyPatch):
    from backend.database import _execute

    session_id = "rbac_budget"
    token = _jwt_for("operator", monkeypatch)
    response = _client(token).post(
        f"/api/governance/budget/{session_id}",
        json={"daily_budget_usd": 9.0, "monthly_budget_usd": 9.0},
    )
    assert response.status_code == 403
    rows = _execute("SELECT session_id FROM session_metadata WHERE session_id = ?", (session_id,))
    assert not rows


def test_budget_editor_jwt_succeeds(monkeypatch: pytest.MonkeyPatch):
    from backend.database import _execute

    session_id = "rbac_budget_ok"
    token = _jwt_for("editor", monkeypatch)
    response = _client(token).post(
        f"/api/governance/budget/{session_id}",
        json={"daily_budget_usd": 1.5, "monthly_budget_usd": 4.0},
    )
    assert response.status_code == 200
    rows = _execute(
        "SELECT daily_budget_usd, monthly_budget_usd FROM session_metadata WHERE session_id = ?",
        (session_id,),
    )
    assert rows
    assert float(rows[0][0]) == 1.5
    assert float(rows[0][1]) == 4.0


def test_skills_distill_operator_is_403_and_does_not_write(monkeypatch: pytest.MonkeyPatch):
    token = _jwt_for("operator", monkeypatch)
    with (
        patch("backend.skill_loop.get_skill_distiller") as distiller,
        patch("backend.database.get_decision_logs", return_value=[{"id": 1}]) as logs,
    ):
        auto = _client(token).post("/api/skills/distill/auto")
        single = _client(token).post("/api/skills/distill/1")
    assert auto.status_code == 403
    assert single.status_code == 403
    distiller.assert_not_called()
    logs.assert_not_called()


def test_skills_distill_editor_jwt_reaches_distiller(monkeypatch: pytest.MonkeyPatch):
    token = _jwt_for("editor", monkeypatch)
    fake = type(
        "D",
        (),
        {
            "process_undistilled_logs": staticmethod(lambda **_k: []),
            "distill_log_entry": staticmethod(lambda _log: {"name": "s"}),
            "save_and_index_skill": staticmethod(lambda skill: skill),
        },
    )()
    with patch("backend.skill_loop.get_skill_distiller", return_value=fake):
        auto = _client(token).post("/api/skills/distill/auto?min_steps=3&limit=1")
    assert auto.status_code == 200


def test_market_alerts_operator_is_403_and_does_not_write(monkeypatch: pytest.MonkeyPatch):
    from backend.price_monitor import price_monitor

    before = list(price_monitor.get_alerts())
    token = _jwt_for("operator", monkeypatch)
    created = _client(token).post("/api/market/alerts", json={"symbol": "btc", "target_price": 1.0, "condition": "above"})
    deleted = _client(token).delete("/api/market/alerts/missing")
    assert created.status_code == 403
    assert deleted.status_code == 403
    assert price_monitor.get_alerts() == before


def test_market_alerts_editor_jwt_succeeds(monkeypatch: pytest.MonkeyPatch):
    from backend.price_monitor import price_monitor

    token = _jwt_for("editor", monkeypatch)
    created = _client(token).post(
        "/api/market/alerts",
        json={"symbol": "rbaccoin", "target_price": 1.0, "condition": "above"},
    )
    assert created.status_code == 200
    alert_id = created.json()["alert"]["id"]
    try:
        assert any(a["id"] == alert_id for a in price_monitor.get_alerts())
        deleted = _client(token).delete(f"/api/market/alerts/{alert_id}")
        assert deleted.status_code == 200
    finally:
        price_monitor.cancel_alert(alert_id)


def test_history_writes_operator_is_403_and_does_not_write(monkeypatch: pytest.MonkeyPatch):
    from backend.database import get_chat_history, get_session_title, save_message, save_session_title

    session_id = "rbac_hist"
    save_message(session_id, "user", "keep")
    save_session_title(session_id, "keep-title")
    token = _jwt_for("operator", monkeypatch)
    client = _client(token)
    statuses = [
        client.post(f"/api/history/{session_id}/agent", json={"agent_id": "other"}).status_code,
        client.post(f"/api/history/{session_id}/rename", json={"title": "nope"}).status_code,
        client.post(f"/api/history/{session_id}/archive").status_code,
        client.post(f"/api/history/{session_id}/fork").status_code,
        client.delete(f"/api/history/{session_id}").status_code,
    ]
    assert statuses == [403] * 5
    assert get_session_title(session_id) == "keep-title"
    assert get_chat_history(session_id, limit=10)


def test_history_writes_editor_jwt_succeeds(monkeypatch: pytest.MonkeyPatch):
    from backend.database import get_session_title, save_message

    session_id = "rbac_hist_ok"
    save_message(session_id, "user", "hello")
    token = _jwt_for("editor", monkeypatch)
    client = _client(token)
    renamed = client.post(f"/api/history/{session_id}/rename", json={"title": "ok-title"})
    assert renamed.status_code == 200
    assert get_session_title(session_id) == "ok-title"
    forked = client.post(f"/api/history/{session_id}/fork")
    assert forked.status_code == 200
    deleted = client.delete(f"/api/history/{session_id}")
    assert deleted.status_code == 200


def test_parse_pdf_operator_is_403_and_does_not_read_file(monkeypatch: pytest.MonkeyPatch):
    token = _jwt_for("operator", monkeypatch)
    with patch("pypdf.PdfReader") as reader:
        response = _client(token).post(
            "/api/parse-pdf",
            files={"file": ("doc.pdf", io.BytesIO(b"%PDF-1.4\n"), "application/pdf")},
        )
    assert response.status_code == 403
    reader.assert_not_called()


def test_parse_pdf_editor_jwt_reaches_parser(monkeypatch: pytest.MonkeyPatch):
    token = _jwt_for("editor", monkeypatch)
    response = _client(token).post(
        "/api/parse-pdf",
        files={"file": ("doc.pdf", io.BytesIO(b"%PDF-1.4\n"), "application/pdf")},
    )
    assert response.status_code != 403
    assert response.status_code != 401


def test_jwt_roles_claim_does_not_grant_admin_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """RBAC-0: a roles claim is not a grant. DB viewer cannot POST /api/config."""
    monkeypatch.setenv("JWT_SECRET", _JWT_SECRET)
    ensure_user("claimed-admin-write", role="viewer", email="claimed-admin-write@example.test")
    now = int(time.time())
    token = _sign_jwt(
        {"sub": "claimed-admin-write", "roles": ["admin"], "exp": now + 3600},
        _JWT_SECRET,
    )
    original_prompt = agent_instance.system_prompt
    response = _client(token).post("/api/config", json={"system_prompt": "should-not-land"})
    assert response.status_code == 403
    assert agent_instance.system_prompt == original_prompt


def test_local_admin_session_still_writes_config_and_tasks() -> None:
    token = create_session()
    original_prompt = agent_instance.system_prompt
    try:
        config = _client(token).post("/api/config", json={"system_prompt": "otp-ok"})
        assert config.status_code == 200
        task = _client(token).post("/api/tasks", json={"title": "otp-task"})
        assert task.status_code == 200
    finally:
        agent_instance.system_prompt = original_prompt
