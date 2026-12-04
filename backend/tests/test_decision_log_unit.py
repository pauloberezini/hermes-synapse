"""Unit tests for the immutable decision log and verification."""

from __future__ import annotations

import json
import threading
import pytest

from backend import decision_log as dl
from backend.identity import Principal

ADMIN = Principal(subject="alice", roles=("admin",))


def _append(i: int, event: str = "REQUESTED") -> str:
    return dl.append(
        event,
        request_id=i,
        actor="agent:a",
        action_name="execute_command",
        payload={"command": f"echo {i}"},
        bundle_hash=None,
    )


def test_first_entry_links_to_genesis() -> None:
    _append(1)
    rows = list(dl.history(1))
    assert rows[0]["prev_hash"] == dl.GENESIS


def test_chain_links() -> None:
    h1 = _append(1)
    _append(2)
    assert dl.history(2)[0]["prev_hash"] == h1


def test_verify_ok_on_clean_chain() -> None:
    for i in range(5):
        _append(i)
    r = dl.verify()
    assert r.ok and r.checked == 5


def test_update_blocked_by_storage() -> None:
    _append(1)
    with pytest.raises(Exception, match="append-only"):
        from backend.database import _execute

        _execute("UPDATE approval_decisions SET reason='x'")


def test_delete_blocked_by_storage() -> None:
    _append(1)
    with pytest.raises(Exception, match="append-only"):
        from backend.database import _execute

        _execute("DELETE FROM approval_decisions")


def test_verify_detects_tamper(tamper_decision_row) -> None:  # fixture drops trigger, edits row 3, restores trigger
    for i in range(5):
        _append(i)
    tamper_decision_row(seq=3, reason="forged")
    r = dl.verify()
    assert not r.ok and r.first_bad_seq == 3


def test_concurrent_appends_keep_linear_chain() -> None:
    ts = [threading.Thread(target=_append, args=(i,)) for i in range(20)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert dl.verify().ok


def _forked_prev_hashes() -> dict[str, int]:
    from collections import Counter
    from backend.database import _execute

    rows = _execute("SELECT prev_hash FROM approval_decisions")
    counts = Counter(h for (h,) in rows)
    return {h: n for h, n in counts.items() if n > 1}


def test_postgres_chain_uses_transaction_advisory_lock(monkeypatch) -> None:
    """Postgres serializes a tenant chain with pg_advisory_xact_lock in the writer xact."""
    from backend import database

    captured: list[tuple[str, tuple | None]] = []

    class _Cur:
        def execute(self, sql, params=None):
            captured.append((str(sql), params))

        def fetchone(self):
            return (1,)

    class _Conn:
        def cursor(self):
            return _Cur()

    fake = object.__new__(database.PostgresBackend)
    monkeypatch.setattr(database, "_get_backend", lambda: fake)
    dl._acquire_db_chain_lock(_Conn(), "tenant-a")
    assert any("pg_advisory_xact_lock" in sql for sql, _ in captured)
    params = next(p for sql, p in captured if "pg_advisory_xact_lock" in sql)
    assert params is not None and len(params) == 2


def test_chain_lock_is_held_until_commit(monkeypatch) -> None:
    """Process lock must still be held when the outer transaction commits."""
    from contextlib import contextmanager
    from backend.database import SQLiteBackend
    from backend.governance import ApprovalQueue

    seen = {"locked": None}
    orig = SQLiteBackend.connect

    class _Probe:
        def __init__(self, conn):
            object.__setattr__(self, "_conn", conn)

        def commit(self, *a, **k):
            seen["locked"] = dl._chain_lock.locked()
            return self._conn.commit(*a, **k)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    @contextmanager
    def wrapping_connect(self):
        with orig(self) as conn:
            yield _Probe(conn)

    monkeypatch.setattr(SQLiteBackend, "connect", wrapping_connect)
    ApprovalQueue.request_approval("agent", "execute_command", {"command": "echo lock"})
    assert seen["locked"] is True


def test_parallel_request_approval_keeps_linear_chain() -> None:
    """Outer-tx REQUESTED appends must not share a prev_hash (N>=20 threads)."""
    from backend.governance import ApprovalQueue

    n = 24
    errors: list[BaseException] = []

    def _one(i: int) -> None:
        try:
            ApprovalQueue.request_approval(
                "agent",
                "execute_command",
                {"command": f"echo {i}"},
            )
        except BaseException as exc:
            errors.append(exc)

    ts = [threading.Thread(target=_one, args=(i,)) for i in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors, errors
    forks = _forked_prev_hashes()
    assert forks == {}, f"forked prev_hash count={len(forks)} {forks}"
    result = dl.verify()
    assert result.ok, f"verify failed: {result.error} seq={result.first_bad_seq}"
    assert result.checked >= n


def test_postgres_parallel_appends_keep_linear_chain() -> None:
    """Same N>=20 fork check on live Postgres when HERMES_TEST_POSTGRES_URL is set."""
    import os

    url = os.environ.get("HERMES_TEST_POSTGRES_URL", "").strip()
    if not url:
        pytest.skip("HERMES_TEST_POSTGRES_URL not set")

    from backend import database as db_mod
    from backend.governance import ApprovalQueue

    backend = db_mod.PostgresBackend(url)
    db_mod._set_backend_for_tests(backend)
    try:
        db_mod.init_db()
        with backend.connect() as conn:
            cur = conn.cursor()
            for table in ("approval_evidence", "approval_requests", "approval_decisions"):
                cur.execute(f"DELETE FROM {table}")
            conn.commit()

        n = 24
        errors: list[BaseException] = []

        def _one(i: int) -> None:
            try:
                ApprovalQueue.request_approval(
                    "agent",
                    "execute_command",
                    {"command": f"echo pg-{i}"},
                )
            except BaseException as exc:
                errors.append(exc)

        ts = [threading.Thread(target=_one, args=(i,)) for i in range(n)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        assert not errors, errors
        forks = _forked_prev_hashes()
        assert forks == {}, f"forked prev_hash count={len(forks)} {forks}"
        result = dl.verify()
        assert result.ok, f"verify failed: {result.error} seq={result.first_bad_seq}"
        assert result.checked >= n
    finally:
        db_mod._set_backend_for_tests(db_mod.SQLiteBackend())


def test_evidence_update_is_rejected_and_delete_is_allowed() -> None:
    from backend.evidence import build_bundle
    from backend.governance import ApprovalQueue

    bundle = build_bundle("agent", "execute_command", {"command": "echo hi"}, None)
    request_id = ApprovalQueue.request_approval(
        "agent",
        "execute_command",
        {"command": "echo hi"},
        bundle=bundle,
    )
    with pytest.raises(Exception, match="append-only"):
        from backend.database import _execute

        _execute(
            "UPDATE approval_evidence SET bundle_hash = ? WHERE request_id = ?",
            ("x", request_id),
        )
    from backend.database import _execute

    _execute("DELETE FROM approval_evidence WHERE request_id = ?", (request_id,))
    left = _execute("SELECT request_id FROM approval_evidence WHERE request_id = ?", (request_id,))
    assert left == []


def test_verify_detects_edited_evidence() -> None:
    from backend.database import _execute
    from backend.evidence import build_bundle
    from backend.governance import ApprovalQueue

    bundle = build_bundle("agent", "execute_command", {"command": "echo hi"}, None)
    request_id = ApprovalQueue.request_approval(
        "agent",
        "execute_command",
        {"command": "echo hi"},
        bundle=bundle,
    )
    assert dl.verify().ok
    stored = _execute("SELECT bundle_json FROM approval_evidence WHERE request_id = ?", (request_id,))
    edited = json.loads(stored[0][0])
    edited["inputs"] = {"command": "tampered"}
    _execute("DROP TRIGGER IF EXISTS approval_evidence_no_update")
    _execute(
        "UPDATE approval_evidence SET bundle_json = ? WHERE request_id = ?",
        (json.dumps(edited), request_id),
    )
    result = dl.verify()
    assert result.ok is False
    assert result.error == "bundle_hash mismatch"


def test_reason_is_pii_redacted() -> None:
    dl.append(
        "REJECTED",
        request_id=1,
        actor=ADMIN,
        action_name="x",
        payload={},
        bundle_hash=None,
        reason="call me +1 415 555 0100",
    )
    assert "555" not in dl.history(1)[0]["reason"]
