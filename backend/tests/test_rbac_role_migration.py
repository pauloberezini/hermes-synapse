"""Idempotent role migration from the current main schema, audit, owner warning."""

from __future__ import annotations

import logging
import os
import sqlite3
import tempfile
import time
from pathlib import Path

import pytest

from backend import database as db_mod
from backend.auth import (
    migrate_user_roles,
    mask_email,
    warn_if_owner_unpinned,
)
from backend.decision_log import verify as verify_chain


_LEGACY_AUTH_SQL = """
CREATE TABLE IF NOT EXISTS auth_sessions (
    token_sha256 TEXT PRIMARY KEY,
    subject TEXT NOT NULL DEFAULT 'local-admin',
    roles TEXT NOT NULL DEFAULT 'admin',
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    revoked_at INTEGER
);
CREATE TABLE IF NOT EXISTS auth_otp (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    code_hash TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    locked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approval_decisions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    request_id INTEGER NOT NULL,
    event TEXT NOT NULL,
    actor_subject TEXT NOT NULL,
    actor_roles TEXT NOT NULL,
    auth_method TEXT NOT NULL,
    action_name TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    bundle_hash TEXT,
    reason TEXT,
    occurred_at TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL UNIQUE
);
"""


def _seed_legacy_sessions(conn: sqlite3.Connection) -> None:
    now = int(time.time())
    conn.execute(
        "INSERT INTO auth_sessions (token_sha256, subject, roles, created_at, expires_at, last_seen_at) "
        "VALUES (?, ?, 'admin', ?, ?, ?)",
        ("aa" * 32, "early-user", now - 100, now + 3600, now),
    )
    conn.execute(
        "INSERT INTO auth_sessions (token_sha256, subject, roles, created_at, expires_at, last_seen_at) "
        "VALUES (?, ?, 'admin', ?, ?, ?)",
        ("bb" * 32, "late-user", now, now + 3600, now),
    )
    conn.commit()


def _user_roles() -> dict[str, str]:
    rows = db_mod._execute("SELECT id, role FROM users")
    return {r[0]: r[1] for r in rows}


def _migration_audit_count() -> int:
    rows = db_mod._execute(
        "SELECT COUNT(*) FROM approval_decisions WHERE event = 'ROLE_CHANGED' AND action_name = 'rbac.migrate'"
    )
    return int(rows[0][0]) if rows else 0


def _chain_len() -> int:
    rows = db_mod._execute("SELECT COUNT(*) FROM approval_decisions")
    return int(rows[0][0]) if rows else 0


def test_mask_email_never_emits_full_address():
    assert mask_email("jane@example.com") == "j***@example.com"
    assert "jane" not in mask_email("jane@example.com")
    assert mask_email("") == "(no email)"
    assert "@" not in mask_email("not-an-email") or mask_email("not-an-email") == "(no email)"


def test_migration_on_legacy_otp_db_makes_earliest_user_admin(monkeypatch, caplog):
    monkeypatch.delenv("HERMES_OWNER_EMAIL", raising=False)
    tmp = tempfile.mkdtemp(prefix="rbac_mig_")
    path = os.path.join(tmp, "legacy.db")
    conn = sqlite3.connect(path)
    conn.executescript(_LEGACY_AUTH_SQL)
    _seed_legacy_sessions(conn)
    conn.execute("UPDATE auth_sessions SET subject = 'early-user' WHERE token_sha256 = ?", ("aa" * 32,))
    # attach emails via a users-less DB: store email in a side table the migrator must not require
    conn.commit()
    conn.close()

    db_mod.DB_DIR = tmp
    db_mod.DB_PATH = path
    db_mod._set_backend_for_tests(db_mod.SQLiteBackend())
    db_mod.init_db()

    roles = _user_roles()
    assert roles["early-user"] == "admin"
    assert roles["late-user"] == "viewer"
    assert _migration_audit_count() >= 1
    result = verify_chain()
    assert result.ok, result.error
    # re-run is a no-op for roles and audit
    before = _migration_audit_count()
    migrate_user_roles()
    migrate_user_roles()
    assert _user_roles() == roles
    assert _migration_audit_count() == before
    assert verify_chain().ok


def test_hermes_owner_email_override(monkeypatch):
    monkeypatch.setenv("HERMES_OWNER_EMAIL", "owner@example.test")
    from backend.auth import ensure_user

    ensure_user("early", role="viewer", email="early@example.test")
    ensure_user("owner-id", role="viewer", email="owner@example.test")
    migrate_user_roles()
    roles = _user_roles()
    assert roles["owner-id"] == "admin"
    assert roles["early"] == "viewer"
    rows = db_mod._execute(
        "SELECT reason FROM approval_decisions WHERE event = 'ROLE_CHANGED' AND action_name = 'rbac.migrate'"
    )
    dumped = " ".join(str(r[0]) for r in rows)
    assert "owner@example.test" not in dumped
    assert "via=env" in dumped
    assert verify_chain().ok


def test_unpinned_owner_logs_warning_with_masked_email_every_startup(monkeypatch, caplog):
    monkeypatch.delenv("HERMES_OWNER_EMAIL", raising=False)
    from backend.auth import ensure_user

    db_mod._execute("DELETE FROM users")
    ensure_user("uid-42", role="admin", email="jane@example.com")
    caplog.set_level(logging.WARNING)
    warn_if_owner_unpinned()
    warn_if_owner_unpinned()
    text = caplog.text
    assert "HERMES_OWNER_EMAIL" in text
    assert "uid-42" in text
    assert "j***@example.com" in text
    assert "jane@example.com" not in text
    assert text.count("uid-42") >= 2


def _audit_blob() -> str:
    rows = db_mod._execute("SELECT * FROM approval_decisions")
    return " ".join(str(x) for row in rows for x in row)


def test_role_audit_masks_email_like_ids_in_every_column(monkeypatch):
    from backend.auth import _MIGRATION_FLAG, ensure_user, set_role

    owner = "owner-audit@example.test"
    monkeypatch.setenv("HERMES_OWNER_EMAIL", owner)
    db_mod._execute("DELETE FROM users")
    db_mod._execute("DELETE FROM app_settings WHERE key = ?", (_MIGRATION_FLAG,))
    ensure_user(owner, role="viewer", email=owner)
    migrate_user_roles()
    ensure_user("keeper-audit", role="admin")
    set_role(owner, "editor", actor=owner)
    blob = _audit_blob()
    assert owner not in blob
    assert "o***@example.test" in blob
    assert verify_chain().ok


def test_promote_demote_promote_writes_three_rows_remigration_writes_zero(monkeypatch):
    from backend.auth import _MIGRATION_FLAG, ensure_user, set_role

    owner = "owner-repromote@example.test"
    monkeypatch.setenv("HERMES_OWNER_EMAIL", owner)
    db_mod._execute("DELETE FROM users")
    db_mod._execute("DELETE FROM approval_decisions")
    db_mod._execute("DELETE FROM app_settings WHERE key = ?", (_MIGRATION_FLAG,))
    migrate_user_roles()
    assert (db_mod.get_user(owner) or {}).get("role") == "admin"
    ensure_user("keeper-repromote", role="admin")
    set_role(owner, "viewer", actor="cli")
    assert (db_mod.get_user(owner) or {}).get("role") == "viewer"
    db_mod._execute("DELETE FROM app_settings WHERE key = ?", (_MIGRATION_FLAG,))
    migrate_user_roles()
    assert (db_mod.get_user(owner) or {}).get("role") == "admin"
    rows = db_mod._execute(
        "SELECT event, action_name, reason FROM approval_decisions WHERE event = 'ROLE_CHANGED' ORDER BY seq"
    )
    owner_rows = [r for r in rows if owner not in str(r[2] or "") and "o***@example.test" in str(r[2] or "")]
    # three role changes for the owner: migrate promote, set-role demote, migrate promote
    assert len(owner_rows) == 3, owner_rows
    actions = [r[1] for r in owner_rows]
    assert actions.count("rbac.migrate") == 2
    assert actions.count("rbac.set_role") == 1
    after = len(rows)
    migrate_user_roles()
    db_mod._execute("DELETE FROM app_settings WHERE key = ?", (_MIGRATION_FLAG,))
    migrate_user_roles()
    later = db_mod._execute(
        "SELECT event, action_name, reason FROM approval_decisions WHERE event = 'ROLE_CHANGED' ORDER BY seq"
    )
    assert len(later) == after
    assert verify_chain().ok


def test_flagged_restart_creates_missing_session_subject_as_viewer(monkeypatch):
    from fastapi.testclient import TestClient

    from backend.auth import _MIGRATION_FLAG, create_session, get_user_roles
    from backend.main import app

    owner = "owner-flagged@example.test"
    monkeypatch.setenv("HERMES_OWNER_EMAIL", owner)
    db_mod._execute("DELETE FROM users")
    db_mod._execute("DELETE FROM auth_sessions")
    db_mod._execute("DELETE FROM approval_decisions")
    db_mod._execute("DELETE FROM app_settings WHERE key = ?", (_MIGRATION_FLAG,))
    migrate_user_roles()
    assert db_mod.get_setting(_MIGRATION_FLAG) == "1"
    assert (db_mod.get_user(owner) or {}).get("role") == "admin"
    now = int(time.time())
    db_mod.upsert_auth_session("cc" * 32, "orphan-sess", "admin", now, now + 3600, now)
    assert db_mod.get_user("orphan-sess") is None
    before = _chain_len()
    migrate_user_roles()
    row = db_mod.get_user("orphan-sess") or {}
    assert row.get("role") == "viewer"
    assert _chain_len() == before + 1
    token = create_session(subject="orphan-sess")
    assert get_user_roles(token) == ["viewer"]
    resp = TestClient(app, headers={"Authorization": f"Bearer {token}"}).post(
        "/api/governance/audit/key"
    )
    assert resp.status_code == 403
    migrate_user_roles()
    migrate_user_roles()
    assert (db_mod.get_user("orphan-sess") or {}).get("role") == "viewer"
    assert _chain_len() == before + 1
    assert verify_chain().ok


def test_migration_already_logged_uses_masked_reason(monkeypatch):
    from backend.auth import _MIGRATION_FLAG, _migration_already_logged, ensure_user

    owner = "owner-idem@example.test"
    monkeypatch.setenv("HERMES_OWNER_EMAIL", owner)
    db_mod._execute("DELETE FROM users")
    db_mod._execute("DELETE FROM app_settings WHERE key = ?", (_MIGRATION_FLAG,))
    ensure_user(owner, role="viewer", email=owner)
    migrate_user_roles()
    assert _migration_already_logged(owner, "viewer", "admin") is True
    before = _migration_audit_count()
    db_mod._execute("DELETE FROM app_settings WHERE key = ?", (_MIGRATION_FLAG,))
    migrate_user_roles()
    migrate_user_roles()
    assert _user_roles()[owner] == "admin"
    assert _migration_audit_count() == before


def test_migration_demotes_implicit_admin_and_audits(monkeypatch, caplog):
    from backend.auth import _MIGRATION_FLAG

    owner = "owner-implicit@example.test"
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("HERMES_OWNER_EMAIL", owner)
    db_mod._execute("DELETE FROM users")
    db_mod._execute("DELETE FROM auth_sessions")
    db_mod._execute("DELETE FROM approval_decisions")
    db_mod._execute("DELETE FROM app_settings WHERE key = ?", (_MIGRATION_FLAG,))
    now = int(time.time())
    db_mod.upsert_auth_session("aa" * 32, "local-admin", "admin", now - 50, now + 3600, now)
    db_mod.upsert_auth_session("bb" * 32, "other-admin", "admin", now - 10, now + 3600, now)
    before = _migration_audit_count()
    migrate_user_roles()
    assert (db_mod.get_user("local-admin") or {}).get("role") == "viewer"
    assert (db_mod.get_user("other-admin") or {}).get("role") == "viewer"
    rows = db_mod._execute(
        "SELECT reason FROM approval_decisions WHERE event = 'ROLE_CHANGED' AND action_name = 'rbac.migrate'"
    )
    reasons = [str(r[0] or "") for r in rows]
    demotions = [r for r in reasons if "admin->viewer" in r]
    assert _migration_audit_count() > before
    assert len(demotions) >= 2
    assert any("local-admin" in r for r in demotions)
    assert any("other-admin" in r for r in demotions)
    blob = " ".join(reasons)
    assert owner not in blob
    assert owner not in caplog.text
    assert verify_chain().ok


def test_migration_audit_has_no_emails_and_names_user_ids(monkeypatch):
    from backend.auth import ensure_user

    monkeypatch.delenv("HERMES_OWNER_EMAIL", raising=False)
    db_mod._execute("DELETE FROM users")
    ensure_user("mig-a", role="viewer", email="secret.owner@example.test")
    migrate_user_roles()
    rows = db_mod._execute(
        "SELECT actor_subject, reason, action_name FROM approval_decisions WHERE action_name LIKE 'rbac.%'"
    )
    blob = " ".join(str(x) for row in rows for x in row)
    assert "secret.owner@example.test" not in blob
    assert "mig-a" in blob


def _live_postgres_url() -> str:
    url = os.environ.get("HERMES_TEST_POSTGRES_URL", "").strip()
    require = os.environ.get("HERMES_REQUIRE_POSTGRES_TESTS", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    if url:
        return url
    if require:
        pytest.fail("HERMES_TEST_POSTGRES_URL is required when HERMES_REQUIRE_POSTGRES_TESTS=1")
    pytest.skip("HERMES_TEST_POSTGRES_URL not set")


def test_migration_idempotent_on_live_postgres(monkeypatch):
    url = _live_postgres_url()
    monkeypatch.delenv("HERMES_OWNER_EMAIL", raising=False)
    backend = db_mod.PostgresBackend(url)
    db_mod._set_backend_for_tests(backend)
    try:
        db_mod.init_db()
        db_mod._execute("DELETE FROM users")
        db_mod._execute(
            "DELETE FROM app_settings WHERE key = ?",
            ("rbac_role_source_migrated",),
        )
        from backend.auth import ensure_user

        ensure_user("early-pg", role="viewer")
        ensure_user("late-pg", role="viewer")
        db_mod._execute("UPDATE users SET created_at = 1 WHERE id = ?", ("early-pg",))
        db_mod._execute("UPDATE users SET created_at = 2 WHERE id = ?", ("late-pg",))
        migrate_user_roles()
        roles = _user_roles()
        assert roles["early-pg"] == "admin"
        assert roles["late-pg"] == "viewer"
        before = _migration_audit_count()
        assert before >= 1
        migrate_user_roles()
        migrate_user_roles()
        assert _user_roles() == roles
        assert _migration_audit_count() == before
        result = verify_chain()
        assert result.ok, result.error
    finally:
        db_mod._set_backend_for_tests(db_mod.SQLiteBackend())
