"""Unit tests for the immutable decision log and verification."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

import pytest

from backend import decision_log as dl
from backend.identity import Principal

_ROOT = Path(__file__).resolve().parents[2]
_VERIFIER = _ROOT / "scripts" / "verify_decision_log.py"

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


def _forked_prev_hashes(tenant_id: str | None = None) -> dict[str, int]:
    from collections import Counter
    from backend.database import _execute

    if tenant_id is not None:
        rows = _execute(
            "SELECT prev_hash FROM approval_decisions WHERE tenant_id = ?",
            (tenant_id,),
        )
        counts = Counter(h for (h,) in rows)
        return {h: n for h, n in counts.items() if n > 1}
    rows = _execute("SELECT tenant_id, prev_hash FROM approval_decisions")
    counts = Counter((t, h) for t, h in rows)
    return {f"{t}:{h[:12]}": n for (t, h), n in counts.items() if n > 1}


def _assert_linear_tenant_chain(tenant_id: str, min_rows: int) -> None:
    from backend.database import _execute

    rows = _execute(
        "SELECT seq, prev_hash, entry_hash FROM approval_decisions "
        "WHERE tenant_id = ? ORDER BY seq",
        (tenant_id,),
    )
    assert len(rows) >= min_rows, f"{tenant_id}: {len(rows)} rows, want >= {min_rows}"
    seqs = [int(r[0]) for r in rows]
    assert seqs == sorted(set(seqs)), f"{tenant_id}: seq not unique/increasing {seqs[:8]}..."
    forks = _forked_prev_hashes(tenant_id)
    assert forks == {}, f"{tenant_id} forked prev_hash {forks}"
    result = dl.verify(tenant_id)
    assert result.ok, f"{tenant_id} verify failed: {result.error} seq={result.first_bad_seq}"
    assert result.checked == len(rows)


def _assert_global_seq_contiguous() -> None:
    from backend.database import _execute

    rows = _execute("SELECT seq FROM approval_decisions ORDER BY seq")
    seqs = [int(r[0]) for r in rows]
    assert seqs, "no decision rows"
    assert seqs == list(range(seqs[0], seqs[0] + len(seqs))), (
        f"seq gaps: first={seqs[0]} last={seqs[-1]} count={len(seqs)}"
    )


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


def _offline_verify(tmp_path: Path, tenant_id: str) -> None:
    result = dl.verify(tenant_id)
    blob, name = dl.export_zip(tenant_id)
    path = tmp_path / name
    path.write_bytes(blob)
    verified = subprocess.run(
        [sys.executable, str(_VERIFIER), str(path), "--pin", result.head_hash],
        capture_output=True,
        text=True,
    )
    assert verified.returncode == 0, verified.stderr + verified.stdout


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


def test_two_tenant_parallel_request_approval_keeps_linear_chains() -> None:
    """Each tenant is its own chain; GENESIS may appear once per tenant."""
    from backend.governance import ApprovalQueue

    n = 12
    errors: list[BaseException] = []

    def _one(tenant: str, i: int) -> None:
        try:
            ApprovalQueue.request_approval(
                "agent",
                "execute_command",
                {"command": f"echo {tenant}-{i}"},
                tenant_id=tenant,
            )
        except BaseException as exc:
            errors.append(exc)

    ts = [
        threading.Thread(target=_one, args=(tenant, i))
        for tenant in ("alpha", "beta")
        for i in range(n)
    ]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors, errors
    _assert_linear_tenant_chain("alpha", n)
    _assert_linear_tenant_chain("beta", n)
    assert _forked_prev_hashes() == {}


def test_require_postgres_tests_flag_fails_without_url(monkeypatch) -> None:
    monkeypatch.setenv("HERMES_REQUIRE_POSTGRES_TESTS", "1")
    monkeypatch.delenv("HERMES_TEST_POSTGRES_URL", raising=False)
    with pytest.raises(pytest.fail.Exception, match="HERMES_TEST_POSTGRES_URL"):
        _live_postgres_url()


def test_postgres_parallel_appends_keep_linear_chain(tmp_path, monkeypatch) -> None:
    """Live Postgres: 3 rounds × 32 concurrent outer-tx appends × 2 tenants."""
    url = _live_postgres_url()
    from backend import database as db_mod
    from backend.governance import ApprovalQueue
    from backend.gateway.token import MIN_TOKEN_LEN, PATH
    from fastapi.testclient import TestClient
    from backend.main import app

    monkeypatch.setenv("HERMES_DB_POOL_TIMEOUT_S", "60")
    monkeypatch.setenv("HERMES_DB_STATEMENT_TIMEOUT_MS", "60000")
    monkeypatch.setenv("HERMES_DB_CONNECT_TIMEOUT_S", "10")
    monkeypatch.setattr(dl, "_lock_wait_s", lambda: 30.0)
    monkeypatch.setattr(db_mod, "POSTGRES_POOL_SIZE", 32)
    monkeypatch.setattr(db_mod, "POSTGRES_MAX_OVERFLOW", 32)

    backend = db_mod.PostgresBackend(url)
    db_mod._set_backend_for_tests(backend)
    try:
        db_mod.init_db()
        with backend.connect() as conn:
            cur = conn.cursor()
            cur.execute(
                "TRUNCATE TABLE approval_evidence, approval_requests, "
                "approval_decisions RESTART IDENTITY CASCADE"
            )
            conn.commit()

        rounds, n = 3, 32
        errors: list[BaseException] = []

        def _one(tenant: str, round_i: int, i: int) -> None:
            try:
                ApprovalQueue.request_approval(
                    "agent",
                    "execute_command",
                    {"command": f"echo {tenant}-r{round_i}-{i}"},
                    tenant_id=tenant,
                )
            except BaseException as exc:
                errors.append(exc)

        for round_i in range(rounds):
            ts = [
                threading.Thread(target=_one, args=(tenant, round_i, i))
                for tenant in ("alpha", "beta")
                for i in range(n)
            ]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            assert not errors, errors[:3]

        per_tenant = rounds * n
        _assert_linear_tenant_chain("alpha", per_tenant)
        _assert_linear_tenant_chain("beta", per_tenant)
        _assert_global_seq_contiguous()
        _offline_verify(tmp_path, "alpha")
        _offline_verify(tmp_path, "beta")

        canary = "GATEWAY_TOKEN_CANARY_VALUE_32CHRS_XX"
        assert len(canary) >= MIN_TOKEN_LEN
        monkeypatch.setenv("HERMES_GATEWAY_TOKEN", canary)
        monkeypatch.setenv("HERMES_GATEWAY_WAIT", "0")
        client = TestClient(app, headers={"Authorization": f"Bearer {canary}"}, client=("127.0.0.1", 50000))
        gw_errors: list[str] = []

        def _post(i: int) -> None:
            try:
                resp = client.post(
                    PATH,
                    json={
                        "session_id": f"pg_chain_{i}",
                        "tool_name": "Bash",
                        "tool_input": {"command": f"echo gw-{i}"},
                    },
                )
                if resp.status_code != 200:
                    gw_errors.append(f"status {resp.status_code}")
            except Exception as exc:
                gw_errors.append(str(exc))

        for burst in range(3):
            threads = [
                threading.Thread(target=_post, args=(burst * 10 + i,))
                for i in range(10)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        assert not gw_errors, gw_errors
        _assert_linear_tenant_chain("default", 30)
        _assert_global_seq_contiguous()
        _offline_verify(tmp_path, "default")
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


_CHAIN_EVENTS = (
    "REQUESTED",
    "APPROVED",
    "REJECTED",
    "CONSUMED",
    "TIMEOUT",
    "HOOK",
    "ROLE_CHANGED",
    "ROLE_CHANGE_DENIED",
)

_EMAIL_ACTOR = "owner-chain@example.test"


def _row_blob(row: dict) -> str:
    return " ".join("" if v is None else str(v) for v in row.values())


@pytest.mark.parametrize("event", _CHAIN_EVENTS)
def test_append_masks_email_actor_for_every_event_type(event: str) -> None:
    from backend.auth import mask_email

    principal = Principal(subject=_EMAIL_ACTOR, roles=("admin",), auth_method="otp")
    dl.append(
        event,
        request_id=9000,
        actor=principal,
        action_name="execute_command",
        payload={"user_id": _EMAIL_ACTOR},
        bundle_hash=None,
        reason=f"actor={_EMAIL_ACTOR}",
    )
    rows = [r for r in dl.history(9000) if r["event"] == event]
    assert rows
    blob = _row_blob(rows[-1])
    assert _EMAIL_ACTOR not in blob
    assert mask_email(_EMAIL_ACTOR) in rows[-1]["actor_subject"]
    assert rows[-1]["actor_subject"] == mask_email(_EMAIL_ACTOR)


def test_chain_event_param_list_covers_production_append_events() -> None:
    backend_dir = Path(__file__).resolve().parents[1]
    found: set[str] = set()
    for py_file in backend_dir.rglob("*.py"):
        if "tests" in py_file.parts:
            continue
        text = py_file.read_text(encoding="utf-8")
        if "dl_append(" not in text and "decision_log import append" not in text:
            continue
        for event in _CHAIN_EVENTS:
            if f'"{event}"' in text or f"'{event}'" in text:
                found.add(event)
    assert found == set(_CHAIN_EVENTS)


def test_masked_append_still_verifies_and_exports(tmp_path: Path) -> None:
    from backend.auth import mask_email

    principal = Principal(subject=_EMAIL_ACTOR, roles=("admin",), auth_method="otp")
    dl.append(
        "APPROVED",
        request_id=42,
        actor=principal,
        action_name="execute_command",
        payload={},
        bundle_hash=None,
        reason="ok",
    )
    result = dl.verify()
    assert result.ok, result.error
    body, filename = dl.export_zip(exported_by=_EMAIL_ACTOR)
    archive = tmp_path / filename
    archive.write_bytes(body)
    verified = subprocess.run(
        [sys.executable, str(_VERIFIER), str(archive)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert verified.returncode == 0, verified.stderr
    packed = zipfile.ZipFile(io.BytesIO(body))
    dumped = packed.read("decisions.jsonl").decode() + packed.read("manifest.json").decode()
    assert _EMAIL_ACTOR not in dumped
    assert mask_email(_EMAIL_ACTOR) in dumped
    from backend.audit_signing import ensure_install_key
    from hermes_audit_verify import verify_bundle

    ensure_install_key()
    signed_body, _signed_name = dl.export_signed_bundle()
    signed = json.loads(signed_body.decode())
    assert _EMAIL_ACTOR not in json.dumps(signed)
    report = verify_bundle(signed, expected_fingerprint=signed["pubkey_fingerprint"])
    assert report.ok


def test_live_subject_matches_chain_only_when_masked() -> None:
    from backend.auth import mask_email

    live = _EMAIL_ACTOR
    principal = Principal(subject=live, roles=("admin",), auth_method="otp")
    dl.append(
        "REJECTED",
        request_id=43,
        actor=principal,
        action_name="execute_command",
        payload={},
        bundle_hash=None,
    )
    stored = dl.history(43)[-1]["actor_subject"]
    assert stored != live
    assert stored == mask_email(live)
    assert dl.chain_subject(live) == stored


def test_append_masks_email_in_action_name() -> None:
    from backend.auth import mask_email

    email = "tool-user@example.test"
    dl.append(
        "REQUESTED",
        request_id=44,
        actor="agent:gw",
        action_name=f"mcp__svc__mail {email}",
        payload={},
        bundle_hash=None,
        reason="ok",
    )
    row = dl.history(44)[0]
    assert email not in row["action_name"]
    assert mask_email(email) in row["action_name"]
    assert email not in _row_blob(row)
    result = dl.verify()
    assert result.ok, result.error


def test_append_masks_email_in_remaining_free_text_fields() -> None:
    from backend.auth import mask_email

    email = "free-text@example.test"
    principal = Principal(subject="alice", roles=("admin",), auth_method=f"otp+{email}")
    dl.append(
        "HOOK",
        request_id=45,
        actor=principal,
        action_name="execute_command",
        payload={},
        bundle_hash=None,
        reason=f"note {email}",
        auth_method=f"otp+{email}",
        actor_roles=["admin", email],
    )
    row = dl.history(45)[0]
    blob = _row_blob(row)
    assert email not in blob
    assert mask_email(email) in blob
    assert email not in (row.get("auth_method") or "")
    assert email not in (row.get("actor_roles") or "")
    assert email not in (row.get("reason") or "")
    result = dl.verify()
    assert result.ok, result.error
