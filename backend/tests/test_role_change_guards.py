"""Last-admin guard, denied role-change throttling, owner-email mismatch."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import pytest
from fastapi.testclient import TestClient

from backend.auth import create_session, ensure_user, migrate_user_roles, set_role
from backend.decision_log import verify as verify_chain
from backend.main import app
from backend import database as db_mod
from tests.test_atomic_state_transitions import DB_KINDS, N_WORKERS, _backend
from tests.test_rbac_set_role import _jwt

_ROUNDS = 10
_MIGRATION_FLAG = "rbac_role_source_migrated"


def _limit_window() -> tuple[int, int]:
    import backend.auth as auth

    return int(getattr(auth, "ROLE_DENY_LIMIT", 5)), int(getattr(auth, "ROLE_DENY_WINDOW_S", 60))


def _client(token: str) -> TestClient:
    return TestClient(app, headers={"Authorization": f"Bearer {token}"})


def _events(event: str) -> list[tuple]:
    return db_mod._execute(
        "SELECT event, actor_subject, reason FROM approval_decisions WHERE event = ? ORDER BY seq",
        (event,),
    )


def _blob() -> str:
    rows = db_mod._execute("SELECT event, actor_subject, reason, action_name FROM approval_decisions")
    return " ".join(str(x) for row in rows for x in row)


def _flush(now_shift: int = 0) -> None:
    import backend.auth as auth

    flush = getattr(auth, "flush_denied_role_change_audits", None)
    if flush is None:
        return
    if now_shift:
        base = auth._now()
        previous = auth._now
        auth._now = lambda: base + now_shift
        try:
            flush()
        finally:
            auth._now = previous
    else:
        flush()


def _solo_admin(email: str = "solo.admin@example.test") -> str:
    db_mod._execute("DELETE FROM users")
    ensure_user("solo", role="admin", email=email)
    return create_session(subject="solo")


def _active_admin_ids() -> list[str]:
    try:
        rows = db_mod._execute("SELECT id, role, COALESCE(active, 1) FROM users")
        return [r[0] for r in rows if r[1] == "admin" and int(r[2] or 0) == 1]
    except Exception:
        rows = db_mod._execute("SELECT id, role FROM users")
        return [r[0] for r in rows if r[1] == "admin"]


def _run_indexed(n: int, fn):
    start = threading.Barrier(n)

    def _once(i: int):
        start.wait(timeout=10)
        return fn(i)

    with ThreadPoolExecutor(max_workers=n) as pool:
        futs = [pool.submit(_once, i) for i in range(n)]
        return [fut.result() for fut in as_completed(futs, timeout=30)]


def test_last_admin_demote_is_409_and_audited(monkeypatch):
    email = "solo.admin@example.test"
    token = _solo_admin(email)
    limit, window_s = _limit_window()
    clock = {"t": 1_700_000_080}
    monkeypatch.setattr("backend.auth._now", lambda: clock["t"])
    statuses = []
    last = None
    conflict = None
    attempts = limit + 3
    for _ in range(attempts):
        last = _client(token).put("/api/users/solo/role", json={"role": "viewer"})
        statuses.append(last.status_code)
        if last.status_code == 409:
            conflict = last
    assert statuses[:limit] == [409] * limit, statuses
    assert statuses[limit:] == [429] * (attempts - limit), statuses
    assert int(last.headers.get("Retry-After") or "0") >= 1
    assert email not in last.text
    assert conflict is not None
    assert email not in conflict.text
    assert "admin" in conflict.text.lower()
    assert db_mod.get_user("solo")["role"] == "admin"
    before = len(_events("ROLE_CHANGE_DENIED"))
    clock["t"] += window_s
    _flush()
    fresh = _events("ROLE_CHANGE_DENIED")[before:]
    assert 1 <= len(fresh) <= 2, fresh
    blob = " ".join(str(x) for row in fresh for x in row)
    assert email not in blob
    assert "solo" in blob
    assert f"count={attempts}" in blob
    assert verify_chain().ok


def test_last_admin_set_role_and_cli_refuse(capsys):
    from backend.auth import main

    _solo_admin()
    with pytest.raises(Exception) as exc:
        set_role("solo", "viewer", actor="cli")
    assert "solo.admin@example.test" not in str(exc.value)
    assert db_mod.get_user("solo")["role"] == "admin"
    code = main(["set-role", "solo", "editor"])
    captured = capsys.readouterr()
    assert code == 1
    assert "solo.admin@example.test" not in captured.out + captured.err
    assert db_mod.get_user("solo")["role"] == "admin"


def test_owner_counts_as_active_admin():
    db_mod._execute("DELETE FROM users")
    ensure_user("owner-row", role="admin", email="owner.counts@example.test")
    ensure_user("second", role="admin", email="second.admin@example.test")
    token = create_session(subject="owner-row")
    resp = _client(token).put("/api/users/second/role", json={"role": "viewer"})
    assert resp.status_code == 200, resp.text
    assert db_mod.get_user("second")["role"] == "viewer"
    blocked = _client(token).put("/api/users/owner-row/role", json={"role": "viewer"})
    assert blocked.status_code == 409, blocked.text
    assert db_mod.get_user("owner-row")["role"] == "admin"
    assert "owner.counts@example.test" not in blocked.text


def test_deactivate_and_delete_keep_last_active_admin():
    db_mod._execute("DELETE FROM users")
    ensure_user("keep", role="admin")
    ensure_user("drop", role="admin")
    deactivate = getattr(db_mod, "deactivate_user", None)
    delete = getattr(db_mod, "delete_user", None)
    assert callable(deactivate)
    assert callable(delete)
    assert deactivate("drop") is True
    assert "keep" in _active_admin_ids()
    assert "drop" not in _active_admin_ids()
    from backend.auth import _role_cache, get_user_roles

    dropped = create_session(subject="drop")
    _role_cache.pop("drop", None)
    assert get_user_roles(dropped) == ["viewer"]
    assert deactivate("keep") is False
    assert delete("keep") is False
    assert db_mod.get_user("keep")["role"] == "admin"
    assert "keep" in _active_admin_ids()
    db_mod._execute("DELETE FROM users")
    ensure_user("only", role="admin", email="only.admin@example.test")
    assert deactivate("only") is False
    assert delete("only") is False
    assert db_mod.get_user("only") is not None
    assert db_mod.get_user("only")["role"] == "admin"


def test_inactive_admin_does_not_count_as_remaining():
    db_mod._execute("DELETE FROM users")
    ensure_user("live", role="admin")
    ensure_user("parked", role="admin")
    deactivate = getattr(db_mod, "deactivate_user", None)
    assert callable(deactivate)
    assert deactivate("parked") is True
    with pytest.raises(Exception):
        set_role("live", "viewer", actor="cli")
    assert db_mod.get_user("live")["role"] == "admin"


@pytest.mark.parametrize("db_kind", DB_KINDS)
@pytest.mark.parametrize("op", ["demote", "deactivate", "delete"])
def test_last_two_admins_survive_concurrent_removal(db_kind: str, op: str) -> None:
    with _backend(db_kind):
        for round_i in range(_ROUNDS):
            db_mod._execute("DELETE FROM users")
            now = int(time.time())
            for uid in ("admin-a", "admin-b"):
                db_mod._execute(
                    "INSERT INTO users (id, email, role, created_at) VALUES (?, ?, 'admin', ?)",
                    (uid, None, now),
                )

            def _apply(i: int, op=op):
                target = "admin-a" if i % 2 == 0 else "admin-b"
                if op == "demote":
                    return db_mod.set_user_role(target, "viewer")
                fn = getattr(db_mod, "deactivate_user" if op == "deactivate" else "delete_user", None)
                assert callable(fn)
                return fn(target)

            _run_indexed(N_WORKERS, _apply)
            remaining = _active_admin_ids()
            assert len(remaining) == 1, f"{db_kind} {op} round={round_i} remaining={remaining}"
            assert not db_mod.db_is_down()


def test_denied_role_changes_return_429_and_aggregate_audit(monkeypatch):
    limit, window_s = _limit_window()
    token = _jwt("editor", monkeypatch, sub="not-admin")
    ensure_user("target-deny", role="viewer", email="secret.target@example.test")
    admin = create_session()
    clock = {"t": 1_700_000_000}
    monkeypatch.setattr("backend.auth._now", lambda: clock["t"])
    before = len(_events("ROLE_CHANGE_DENIED"))
    statuses = []
    last = None
    attempts = limit + 5
    for _ in range(attempts):
        last = _client(token).put("/api/users/target-deny/role", json={"role": "admin"})
        statuses.append(last.status_code)
    assert statuses[:limit] == [403] * limit, statuses
    assert statuses[limit:] == [429] * 5, statuses
    retry = last.headers.get("Retry-After")
    assert retry is not None and int(retry) >= 1
    assert "secret.target@example.test" not in last.text
    # Successful admin changes are not limited and still audited one-for-one.
    changed = 0
    for role in ("editor", "operator") * (limit + 2):
        ok = _client(admin).put("/api/users/target-deny/role", json={"role": role})
        assert ok.status_code == 200, ok.text
        changed += 1
    clock["t"] += window_s
    _flush()
    denied = _events("ROLE_CHANGE_DENIED")
    fresh = denied[before:]
    assert 1 <= len(fresh) <= 2, fresh
    blob = " ".join(str(x) for row in fresh for x in row)
    assert f"count={attempts}" in blob
    assert "not-admin" in blob
    assert "target-deny" in blob
    assert "secret.target@example.test" not in blob
    changed_rows = _events("ROLE_CHANGED")
    assert len(changed_rows) >= changed
    assert verify_chain().ok
    # A later window accepts another denial and can add one more aggregate row.
    clock["t"] += 1
    again = _client(token).put("/api/users/target-deny/role", json={"role": "admin"})
    assert again.status_code == 403, again.text
    clock["t"] += window_s
    _flush()
    denied_later = _events("ROLE_CHANGE_DENIED")
    assert len(denied_later) <= before + 4
    assert len(denied_later) > len(denied)
    assert verify_chain().ok


def test_owner_email_mismatch_warns_and_audits_once(monkeypatch, caplog):
    import logging

    email = "ghost.owner@example.test"
    monkeypatch.setenv("HERMES_OWNER_EMAIL", email)
    db_mod._execute("DELETE FROM users")
    db_mod._execute("DELETE FROM approval_decisions")
    db_mod.set_setting(_MIGRATION_FLAG, "1")
    ensure_user("keeper", role="admin", email="keeper@example.test")
    caplog.set_level(logging.WARNING)
    migrate_user_roles()
    row = db_mod.get_user_by_email(email)
    assert row is not None
    assert row["role"] == "viewer"
    assert email not in caplog.text
    assert "g***@example.test" in caplog.text
    assert "HERMES_OWNER_EMAIL" in caplog.text
    assert "viewer" in caplog.text.lower()
    first = caplog.text.count("g***@example.test")
    caplog.clear()
    create_session()
    migrate_user_roles()
    assert email not in caplog.text
    assert "g***@example.test" in caplog.text
    blob = _blob()
    assert email not in blob
    assert "g***@example.test" in blob
    assert blob.count("OWNER_EMAIL_MISMATCH") == 1 or blob.count("owner email unmatched") == 1
    assert first >= 1
    assert verify_chain().ok


def test_straggler_session_subject_audited_as_viewer(monkeypatch):
    owner = "owner-straggler@example.test"
    monkeypatch.setenv("HERMES_OWNER_EMAIL", owner)
    db_mod._execute("DELETE FROM users")
    db_mod._execute("DELETE FROM auth_sessions")
    db_mod._execute("DELETE FROM approval_decisions")
    db_mod._execute("DELETE FROM app_settings WHERE key = ?", (_MIGRATION_FLAG,))
    migrate_user_roles()
    assert (db_mod.get_user(owner) or {}).get("role") == "admin"
    now = int(time.time())
    db_mod.upsert_auth_session("dd" * 32, "orphan-straggler", "admin", now, now + 3600, now)
    before = db_mod._execute("SELECT COUNT(*) FROM approval_decisions")
    before_n = int(before[0][0]) if before else 0
    migrate_user_roles()
    row = db_mod.get_user("orphan-straggler") or {}
    assert row.get("role") == "viewer"
    after = db_mod._execute("SELECT COUNT(*) FROM approval_decisions")
    after_n = int(after[0][0]) if after else 0
    assert after_n == before_n + 1
    blob = _blob()
    assert "orphan-straggler" in blob
    assert owner not in blob
    migrate_user_roles()
    again = db_mod._execute("SELECT COUNT(*) FROM approval_decisions")
    assert int(again[0][0]) == after_n
    assert verify_chain().ok
