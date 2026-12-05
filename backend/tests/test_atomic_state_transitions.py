"""Single-winner state transitions under concurrency (SQLite and Postgres)."""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager

import pytest

from backend.governance import BudgetExceededError, BudgetGuard
from backend.marketplace.lifecycle import LifecycleManager, MarketplaceSkillManifest
from backend.mesh import AgentMeshRouter

N_WORKERS = 20


def _postgres_required() -> bool:
    return os.environ.get("HERMES_REQUIRE_POSTGRES_TESTS", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _postgres_url() -> str:
    url = os.environ.get("HERMES_TEST_POSTGRES_URL", "").strip()
    if url:
        return url
    if _postgres_required():
        pytest.fail("HERMES_TEST_POSTGRES_URL is required when HERMES_REQUIRE_POSTGRES_TESTS is set")
    pytest.skip("HERMES_TEST_POSTGRES_URL not set")


def _reset_postgres(pg) -> None:
    with pg.connect() as conn:
        cur = conn.cursor()
        for table in (
            "budget_reservations",
            "marketplace_installations",
            "marketplace_skills",
            "mesh_bids",
            "mesh_rfps",
            "tasks",
            "messages",
            "session_metadata",
            "app_settings",
        ):
            try:
                cur.execute(f"DELETE FROM {table}")
            except Exception:
                conn.rollback()
        conn.commit()


@contextmanager
def _backend(kind: str):
    if kind == "sqlite":
        yield
        return
    if not _postgres_required():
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


def _run_barrier(n: int, fn):
    start = threading.Barrier(n)

    def _once():
        start.wait(timeout=10)
        return fn()

    with ThreadPoolExecutor(max_workers=n) as pool:
        futs = [pool.submit(_once) for _ in range(n)]
        return [fut.result() for fut in as_completed(futs, timeout=30)]


@pytest.mark.parametrize("db_kind", ["sqlite", "postgres"])
def test_budget_check_respects_cap_under_concurrency(db_kind: str) -> None:
    import backend.database as db

    with _backend(db_kind):
        session_id = f"budget_conc_{db_kind}"
        cap = 10.0
        estimate = 1.0
        db._execute("DELETE FROM session_metadata WHERE session_id = ?", (session_id,))
        db._execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
        db._execute(
            "INSERT INTO session_metadata (session_id, title, daily_budget_usd) VALUES (?, ?, ?)",
            (session_id, "Budget concurrency", cap),
        )

        def _once():
            try:
                BudgetGuard.check(session_id, estimate)
                return "ok"
            except BudgetExceededError:
                return "exceeded"

        results = _run_barrier(N_WORKERS, _once)
        ok = results.count("ok")
        exceeded = results.count("exceeded")
        other = N_WORKERS - ok - exceeded
        counts = f"backend={db_kind} ok={ok} exceeded={exceeded} other={other}"
        assert other == 0, counts
        assert ok * estimate <= cap + 1e-9, counts
        assert ok == int(cap / estimate), counts
        assert exceeded == N_WORKERS - ok, counts
        assert not db.db_is_down()


@pytest.mark.parametrize("db_kind", ["sqlite", "postgres"])
def test_budget_check_counts_recorded_spend(db_kind: str) -> None:
    import backend.database as db

    with _backend(db_kind):
        session_id = f"budget_spend_{db_kind}"
        db._execute("DELETE FROM session_metadata WHERE session_id = ?", (session_id,))
        db._execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
        db._execute(
            "INSERT INTO session_metadata (session_id, title, daily_budget_usd) VALUES (?, ?, ?)",
            (session_id, "Budget recorded spend", 1.0),
        )
        BudgetGuard.check(session_id, 0.01)
        db._execute(
            "INSERT INTO messages (session_id, role, content, cost_usd) VALUES (?, ?, ?, ?)",
            (session_id, "assistant", "actual", 1.50),
        )
        with pytest.raises(BudgetExceededError):
            BudgetGuard.check(session_id, 0.01)
        assert not db.db_is_down()


@pytest.mark.parametrize("db_kind", ["sqlite", "postgres"])
def test_task_checkout_single_winner_under_concurrency(db_kind: str) -> None:
    import backend.database as db

    with _backend(db_kind):
        task_id = db.db_create_task(
            title="Concurrent checkout",
            description="one winner",
            status="BACKLOG",
        )
        assert task_id > 0
        agents = [f"agent_{i}" for i in range(N_WORKERS)]
        cursor = threading.Lock()
        idx = {"n": 0}

        def _once():
            with cursor:
                i = idx["n"]
                idx["n"] += 1
            return db.db_checkout_task(task_id, agent_id=agents[i], lock_duration_seconds=300)

        results = _run_barrier(N_WORKERS, _once)
        success = [r for r in results if r.get("status") == "success"]
        locked = [r for r in results if r.get("status") == "locked"]
        other = N_WORKERS - len(success) - len(locked)
        counts = (
            f"backend={db_kind} success={len(success)} locked={len(locked)} other={other}"
        )
        assert other == 0, counts
        assert len(success) == 1, counts
        assert len(locked) == N_WORKERS - 1, counts
        winner = success[0]["assigned_agent_id"]
        tasks = db.db_get_tasks()
        match = [t for t in tasks if t["id"] == task_id]
        assert len(match) == 1
        assert match[0]["status"] == "IN_PROGRESS"
        assert match[0]["assigned_agent_id"] == winner
        assert not db.db_is_down()


@pytest.mark.parametrize("db_kind", ["sqlite", "postgres"])
def test_mesh_award_single_winner_under_concurrency(db_kind: str) -> None:
    import backend.database as db

    with _backend(db_kind):
        router = AgentMeshRouter()
        rfp_id = router.publish_rfp("execute_code", {"script": "print(1)"})
        router.submit_bid(rfp_id, "node_a", capability_score=0.9, load_score=0.1)
        router.submit_bid(rfp_id, "node_b", capability_score=0.5, load_score=0.4)

        results = _run_barrier(N_WORKERS, lambda: router.award_task(rfp_id))
        awarded = [r for r in results if r is not None]
        empty = [r for r in results if r is None]
        counts = f"backend={db_kind} awarded={len(awarded)} empty={len(empty)}"
        assert len(awarded) == 1, counts
        assert len(empty) == N_WORKERS - 1, counts
        assert awarded[0]["awarded_node_id"] == "node_a"
        rows = db._execute(
            "SELECT status, awarded_node_id FROM mesh_rfps WHERE rfp_id = ?",
            (rfp_id,),
        )
        assert rows
        status, node = rows[0][0], rows[0][1]
        assert status == "AWARDED"
        assert node == "node_a"
        assert not db.db_is_down()


@pytest.mark.parametrize("db_kind", ["sqlite", "postgres"])
def test_skill_install_single_winner_under_concurrency(db_kind: str) -> None:
    import backend.database as db

    with _backend(db_kind):
        skill_id = f"skill_conc_{db_kind}"
        LifecycleManager.upsert_skill(
            MarketplaceSkillManifest(
                id=skill_id,
                name=skill_id,
                display_name="Concurrent install",
                tools=["noop"],
            )
        )
        db._execute(
            "UPDATE marketplace_skills SET is_installed = 0 WHERE id = ?",
            (skill_id,),
        )
        db._execute(
            "DELETE FROM marketplace_installations WHERE skill_id = ? OR id = ?",
            (skill_id, skill_id),
        )

        results = _run_barrier(N_WORKERS, lambda: LifecycleManager.install_skill(skill_id))
        claimed = sum(1 for r in results if r.get("claimed") is True)
        installed = sum(1 for r in results if r.get("is_installed") is True)
        counts = f"backend={db_kind} claimed={claimed} installed={installed}"
        assert claimed == 1, counts
        assert installed == N_WORKERS, counts
        skill = LifecycleManager.get_skill(skill_id)
        assert skill is not None
        assert skill["is_installed"] is True
        rows = db._execute(
            "SELECT COUNT(*) FROM marketplace_installations WHERE skill_id = ? AND status = ?",
            (skill_id, "active"),
        )
        assert int(rows[0][0]) == 1
        assert not db.db_is_down()
