"""authorize() is the single RBAC decision point; wrappers delegate; AST guard."""

from __future__ import annotations

import ast
from pathlib import Path

from backend.auth import (
    ACTION_MIN_ROLE,
    ROLE_HIERARCHY,
    authorize,
    check_rbac_permission,
    create_session,
    ensure_user,
)
from backend.identity import Principal

_BACKEND = Path(__file__).resolve().parents[1]
_AUTH_MODULE = _BACKEND / "auth.py"
_ROLE_CONSTANTS = frozenset({"admin", "editor", "operator", "viewer"})
_ROLE_NAMES = frozenset(
    {"role", "roles", "required_role", "user_role", "user_roles", "user_max_level", "required_level"}
)


def test_authorize_allow_and_deny_include_required_role_and_reason():
    ensure_user("u-editor", role="editor")
    user = Principal(subject="u-editor", roles=("editor",), auth_method="jwt")
    allowed = authorize(user, "upload")
    assert allowed.allowed is True
    assert allowed.required_role == "editor"
    assert allowed.reason

    denied = authorize(user, "approvals.resolve")
    assert denied.allowed is False
    assert denied.required_role == "admin"
    assert denied.reason


def test_authorize_accepts_token_and_role_name_actions():
    token = create_session()
    assert authorize(token, "viewer").allowed is True
    assert check_rbac_permission(token, "viewer") is authorize(token, "viewer").allowed


def test_authorize_resource_is_accepted_and_currently_unused():
    token = create_session()
    with_resource = authorize(token, "upload", resource="orchestrator:alpha")
    without = authorize(token, "upload")
    assert with_resource.allowed == without.allowed
    assert "resource" in (authorize.__doc__ or "").lower()


def test_action_min_role_covers_current_write_endpoints():
    assert ACTION_MIN_ROLE["upload"] == "editor"
    assert ACTION_MIN_ROLE["documents.write"] == "editor"
    assert ACTION_MIN_ROLE["approvals.resolve"] == "admin"
    assert ACTION_MIN_ROLE["settings.env"] == "admin"
    assert ACTION_MIN_ROLE["mcp.servers.write"] == "admin"
    assert ACTION_MIN_ROLE["obsidian.write"] == "editor"
    assert ACTION_MIN_ROLE["users.role"] == "admin"
    assert ROLE_HIERARCHY["admin"] > ROLE_HIERARCHY["editor"] > ROLE_HIERARCHY["operator"] > ROLE_HIERARCHY["viewer"]


def test_check_rbac_permission_delegates_to_authorize(monkeypatch):
    calls: list[tuple] = []

    def _spy(user, action, resource=None):
        calls.append((user, action, resource))
        from backend.auth import AuthDecision

        return AuthDecision(allowed=True, required_role=str(action), reason="spy")

    monkeypatch.setattr("backend.auth.authorize", _spy)
    assert check_rbac_permission("tok", "editor") is True
    assert calls == [("tok", "editor", None)]


def _role_compare_hits(tree: ast.AST) -> list[str]:
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "ROLE_HIERARCHY":
            hits.append(f"L{node.lineno}:ROLE_HIERARCHY")
        if not isinstance(node, ast.Compare):
            continue
        consts: list[str] = []
        names: list[str] = []

        def _collect(expr: ast.AST) -> None:
            if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
                consts.append(expr.value.lower())
            elif isinstance(expr, ast.Name):
                names.append(expr.id)
            elif isinstance(expr, ast.Attribute):
                names.append(expr.attr)

        _collect(node.left)
        for cmp in node.comparators:
            _collect(cmp)
        if _ROLE_CONSTANTS.intersection(consts) and _ROLE_NAMES.intersection(names):
            hits.append(f"L{node.lineno}:compare")
    return hits


def test_no_direct_role_or_level_comparisons_outside_auth_module():
    """Production code outside backend/auth.py must not compare RBAC role strings/levels."""
    failures: list[str] = []
    for path in _BACKEND.rglob("*.py"):
        if "tests" in path.parts or path == _AUTH_MODULE:
            continue
        src = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for hit in _role_compare_hits(tree):
            failures.append(f"{path.relative_to(_BACKEND.parent)}:{hit}")
    assert failures == []
