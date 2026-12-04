"""AuthorizationProvider entry-point loading and fail-closed rules."""

from __future__ import annotations

import logging
from importlib.metadata import EntryPoint

from backend.auth import (
    ACTION_MIN_ROLE,
    AuthDecision,
    AuthorizationProvider,
    DefaultAuthorizationProvider,
    authorize,
    ensure_user,
    init_authz_provider,
)
from backend.identity import Principal


class AllowAllProvider:
    """Test double loaded through a real importlib.metadata.EntryPoint."""

    def authorize(self, user, action, resource=None):
        return True


class ReturnsNoneProvider:
    def authorize(self, user, action, resource=None):
        return None


class ReturnsStrProvider:
    def authorize(self, user, action, resource=None):
        return "yes"


class ReturnsIntProvider:
    def authorize(self, user, action, resource=None):
        return 1


class ReturnsFalseProvider:
    def authorize(self, user, action, resource=None):
        return False


class _RaiseAtCallProvider:
    def authorize(self, user, action, resource=None):
        raise RuntimeError("provider boom")


def _viewer():
    ensure_user("prov-viewer", role="viewer")
    return Principal(subject="prov-viewer", roles=("viewer",), auth_method="jwt")


def _admin():
    ensure_user("prov-admin", role="admin")
    return Principal(subject="prov-admin", roles=("admin",), auth_method="jwt")


def _entry_points(ep: EntryPoint | None):
    def _fake(*, group=None, **kwargs):
        if group == "hermes.authz_providers" and ep is not None:
            return (ep,)
        return ()

    return _fake


def _set_provider(monkeypatch, name: str, ep: EntryPoint | None) -> None:
    monkeypatch.setenv("HERMES_AUTHZ_PROVIDER", name)
    monkeypatch.setattr("importlib.metadata.entry_points", _entry_points(ep))
    init_authz_provider()


def test_default_path_matches_built_in_hierarchy(monkeypatch):
    monkeypatch.delenv("HERMES_AUTHZ_PROVIDER", raising=False)
    init_authz_provider()
    builtin = DefaultAuthorizationProvider()
    user = _viewer()
    for action in (*ACTION_MIN_ROLE, "viewer", "editor", "admin"):
        via_authorize = authorize(user, action)
        via_default = builtin.authorize(user, action)
        assert isinstance(via_authorize, AuthDecision)
        assert via_authorize.allowed == via_default.allowed
        assert via_authorize.required_role == via_default.required_role
    admin = _admin()
    assert authorize(admin, "upload").allowed is True
    assert authorize(admin, "users.role").allowed is True
    assert authorize(user, "upload").allowed is False
    assert authorize(user, "viewer").allowed is True
    assert isinstance(builtin, AuthorizationProvider)


def test_unknown_provider_denies_everything(monkeypatch, caplog):
    caplog.set_level(logging.ERROR)
    _set_provider(monkeypatch, "missing-plugin", ep=None)
    text = caplog.text
    assert "missing-plugin" in text
    assert "secret" not in text.lower() or "missing-plugin" in text
    admin = _admin()
    assert authorize(admin, "upload").allowed is False
    assert authorize(admin, "viewer").allowed is False
    assert authorize(_viewer(), "viewer").allowed is False


def test_provider_import_failure_denies_everything(monkeypatch, caplog):
    caplog.set_level(logging.ERROR)
    ep = EntryPoint(
        name="broken",
        value="backend.tests.test_rbac_authz_provider:NotARealSymbol",
        group="hermes.authz_providers",
    )
    _set_provider(monkeypatch, "broken", ep)
    assert "broken" in caplog.text
    assert authorize(_admin(), "admin").allowed is False
    assert authorize(_viewer(), "viewer").allowed is False


def test_provider_raise_at_call_denies(monkeypatch, caplog):
    caplog.set_level(logging.ERROR)
    ep = EntryPoint(
        name="raises",
        value="backend.tests.test_rbac_authz_provider:_RaiseAtCallProvider",
        group="hermes.authz_providers",
    )
    _set_provider(monkeypatch, "raises", ep)
    caplog.clear()
    user = Principal(
        subject="prov-admin",
        roles=("admin",),
        auth_method="jwt",
    )
    ensure_user("prov-admin", role="admin", email="hidden.admin@example.test")
    decision = authorize(user, "upload")
    assert decision.allowed is False
    assert "hidden.admin@example.test" not in caplog.text
    assert "prov-admin" not in caplog.text


def test_provider_non_bool_or_none_denies(monkeypatch):
    cases = (
        ("returns-none", "ReturnsNoneProvider"),
        ("returns-str", "ReturnsStrProvider"),
        ("returns-int", "ReturnsIntProvider"),
        ("returns-false", "ReturnsFalseProvider"),
    )
    for name, cls in cases:
        ep = EntryPoint(
            name=name,
            value=f"backend.tests.test_rbac_authz_provider:{cls}",
            group="hermes.authz_providers",
        )
        _set_provider(monkeypatch, name, ep)
        assert authorize(_admin(), "upload").allowed is False, name


def test_fake_entry_point_provider_is_used(monkeypatch):
    ep = EntryPoint(
        name="allow-all",
        value="backend.tests.test_rbac_authz_provider:AllowAllProvider",
        group="hermes.authz_providers",
    )
    _set_provider(monkeypatch, "allow-all", ep)
    viewer = _viewer()
    assert DefaultAuthorizationProvider().authorize(viewer, "approvals.resolve").allowed is False
    allowed = authorize(viewer, "approvals.resolve")
    assert allowed.allowed is True
