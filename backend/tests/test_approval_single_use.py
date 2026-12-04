"""One approved call authorizes one execution, including under concurrency."""

from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager

import pytest

from backend import decision_log as dl
from backend.gateway.decide import decide
from backend.governance import ApprovalQueue, gate_tool
from backend.identity import Principal
from backend.mcp_client import forget_mcp_server_tools

_ADMIN = Principal("test", ("admin",))

def teardown_function():
    forget_mcp_server_tools("gateway")


def _events_for(request_id: int) -> list[str]:
    return [row["event"] for row in dl.history(int(request_id))]


def _postgres_url() -> str:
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


def _reset_postgres(pg) -> None:
    from backend.database import (
        install_approval_decisions_postgres,
        install_approval_evidence_postgres,
    )

    with pg.connect() as conn:
        cur = conn.cursor()
        cur.execute("DROP TRIGGER IF EXISTS approval_decisions_no_update ON approval_decisions")
        cur.execute("DROP TRIGGER IF EXISTS approval_decisions_no_delete ON approval_decisions")
        cur.execute("DROP TRIGGER IF EXISTS approval_evidence_no_update ON approval_evidence")
        cur.execute(
            "TRUNCATE TABLE approval_evidence, approval_requests, "
            "approval_decisions, decision_log_checkpoints RESTART IDENTITY CASCADE"
        )
        install_approval_decisions_postgres(cur)
        install_approval_evidence_postgres(cur)
        conn.commit()


@contextmanager
def _backend(kind: str):
    if kind == "sqlite":
        yield
        return
    if os.environ.get("HERMES_REQUIRE_POSTGRES_TESTS") != "1":
        pytest.skip("set HERMES_REQUIRE_POSTGRES_TESTS=1 to run against postgres")

    import backend.database as db_mod

    url = _postgres_url()
    try:
        pg = db_mod.PostgresBackend(url)
        with pg.connect() as conn:
            conn.cursor().execute("SELECT 1")
    except Exception as exc:
        pytest.fail(f"HERMES_REQUIRE_POSTGRES_TESTS=1 but postgres is unavailable: {exc}")

    previous = db_mod._backend
    db_mod._set_backend_for_tests(pg)
    try:
        db_mod.init_db()
        _reset_postgres(pg)
        yield
    finally:
        try:
            pg._engine.dispose()
        except Exception:
            pass
        db_mod._set_backend_for_tests(
            previous if previous is not None else db_mod.SQLiteBackend()
        )


def _fire_concurrent(agent_id: str, payload: dict, n: int) -> list:
    start = threading.Barrier(n)
    approved_seen = threading.Barrier(n)
    original_find = ApprovalQueue.find_latest

    def _find(*args, **kwargs):
        match = original_find(*args, **kwargs)
        if match and match.get("status") == ApprovalQueue.STATUS_APPROVED:
            # Hold until every worker has observed the approved row.
            try:
                approved_seen.wait(timeout=10)
            except threading.BrokenBarrierError:
                pass
        return match

    def _once():
        start.wait(timeout=10)
        return decide(agent_id, "execute_command", payload, wait=False)

    ApprovalQueue.find_latest = staticmethod(_find)
    try:
        with ThreadPoolExecutor(max_workers=n) as pool:
            futs = [pool.submit(_once) for _ in range(n)]
            return [fut.result() for fut in as_completed(futs, timeout=30)]
    finally:
        ApprovalQueue.find_latest = original_find


@pytest.mark.parametrize("n", [10, 30])
@pytest.mark.parametrize("db_kind", ["sqlite", "postgres"])
def test_approval_single_use_under_concurrency(db_kind: str, n: int) -> None:
    with _backend(db_kind):
        agent_id = f"single_use_{db_kind}_{n}"
        payload = {"command": f"echo single-use {db_kind} {n}"}

        first = decide(agent_id, "execute_command", payload, wait=False)
        assert first.effect == "pending"
        assert first.request_id is not None
        ApprovalQueue.resolve(first.request_id, "APPROVED", principal=_ADMIN)
        assert ApprovalQueue.get_status(first.request_id) == "APPROVED"

        results = _fire_concurrent(agent_id, payload, n)
        allow = sum(1 for r in results if r.effect == "allow")
        pending = sum(1 for r in results if r.effect == "pending")
        deny = sum(1 for r in results if r.effect == "deny")
        other = n - allow - pending - deny
        consumed_rows = [
            row
            for row in ApprovalQueue.get_all(limit=500)
            if row["agent_id"] == agent_id and row["status"] == "CONSUMED"
        ]
        counts = (
            f"backend={db_kind} n={n} allow={allow} pending={pending} "
            f"deny={deny} other={other} consumed_rows={len(consumed_rows)}"
        )
        print(counts)

        assert other == 0, counts
        assert allow == 1, counts
        assert pending + deny == n - 1, counts
        assert len(consumed_rows) == 1, counts
        assert consumed_rows[0]["id"] == first.request_id
        assert ApprovalQueue.get_status(first.request_id) == "CONSUMED"
        assert _events_for(first.request_id) == ["REQUESTED", "APPROVED", "CONSUMED"]
        verified = dl.verify()
        assert verified.ok, verified.error


def test_consume_returns_true_once_then_false() -> None:
    req_id = ApprovalQueue.request_approval(
        "consume_once",
        "execute_command",
        {"command": "echo once"},
    )
    ApprovalQueue.resolve(req_id, "APPROVED", principal=_ADMIN)
    assert ApprovalQueue.consume(req_id) is True
    assert ApprovalQueue.get_status(req_id) == "CONSUMED"
    assert ApprovalQueue.consume(req_id) is False
    assert ApprovalQueue.get_status(req_id) == "CONSUMED"
    assert _events_for(req_id).count("CONSUMED") == 1


def test_consume_on_pending_or_rejected_returns_false() -> None:
    pending_id = ApprovalQueue.request_approval(
        "consume_pending",
        "execute_command",
        {"command": "echo pending"},
    )
    assert ApprovalQueue.consume(pending_id) is False
    assert ApprovalQueue.get_status(pending_id) == "PENDING"

    rejected_id = ApprovalQueue.request_approval(
        "consume_rejected",
        "execute_command",
        {"command": "echo rejected"},
    )
    ApprovalQueue.resolve(rejected_id, "REJECTED", principal=_ADMIN)
    assert ApprovalQueue.consume(rejected_id) is False
    assert ApprovalQueue.get_status(rejected_id) == "REJECTED"


def test_gate_tool_after_consumed_creates_new_pending() -> None:
    agent_id = "gate_consumed_reuse"
    payload = {"command": "echo reuse"}
    first = json.loads(gate_tool(agent_id, "execute_command", payload) or "")
    assert first["status"] == "PENDING_APPROVAL"
    ApprovalQueue.resolve(first["request_id"], "APPROVED", principal=_ADMIN)
    assert gate_tool(agent_id, "execute_command", payload) is None
    second = json.loads(gate_tool(agent_id, "execute_command", payload) or "")
    assert second["status"] == "PENDING_APPROVAL"
    assert second["request_id"] != first["request_id"]
    assert ApprovalQueue.get_status(first["request_id"]) == "CONSUMED"
