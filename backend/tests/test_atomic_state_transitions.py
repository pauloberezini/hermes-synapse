"""Single-winner state transitions under concurrency (SQLite and Postgres)."""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest

from backend.governance import BudgetExceededError, BudgetGuard
from backend.marketplace.lifecycle import LifecycleManager, MarketplaceSkillManifest
from backend.mesh import AgentMeshRouter

N_WORKERS = 20
DB_KINDS = ("sqlite", "postgres_psycopg2", "postgres_psycopg3")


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
            "budget_reservation_totals",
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


def _driver_url(kind: str, url: str) -> str:
    base = (
        url.replace("postgresql+psycopg2://", "postgresql://")
        .replace("postgresql+psycopg://", "postgresql://")
    )
    if kind == "postgres_psycopg2":
        return base.replace("postgresql://", "postgresql+psycopg2://", 1)
    if kind == "postgres_psycopg3":
        return base.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


@contextmanager
def _backend(kind: str):
    if kind == "sqlite":
        yield
        return
    if not _postgres_required():
        pytest.skip("set HERMES_REQUIRE_POSTGRES_TESTS=1 to run against postgres")
    if kind == "postgres_psycopg2":
        pytest.importorskip("psycopg2")
    elif kind == "postgres_psycopg3":
        pytest.importorskip("psycopg")

    import backend.database as db_mod

    url = _driver_url(kind, _postgres_url())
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


@pytest.mark.parametrize("db_kind", DB_KINDS)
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


@pytest.mark.parametrize("db_kind", DB_KINDS)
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


@pytest.mark.parametrize("db_kind", DB_KINDS)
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


@pytest.mark.parametrize("db_kind", DB_KINDS)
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


@pytest.mark.parametrize("db_kind", DB_KINDS)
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
        installed = sum(1 for r in results if r.get("is_installed") is True)
        claimed_keys = [r for r in results if "claimed" in r]
        counts = f"backend={db_kind} installed={installed}"
        assert not claimed_keys, "claimed is not part of the install response"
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


def _set_session_daily_cap(db, session_id: str, cap: float) -> None:
    db._execute("DELETE FROM session_metadata WHERE session_id = ?", (session_id,))
    db._execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
    db._execute(
        "INSERT INTO session_metadata (session_id, title, daily_budget_usd) VALUES (?, ?, ?)",
        (session_id, "budget", cap),
    )


def _set_global_daily_cap(db, cap: float) -> None:
    db._execute("DELETE FROM messages")
    db._execute("DELETE FROM app_settings WHERE key = ?", ("budget_global_daily_usd",))
    db._execute(
        "INSERT INTO app_settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        ("budget_global_daily_usd", str(cap)),
    )


def _record_spend(db, session_id: str, amount: float) -> None:
    db._execute(
        "INSERT INTO messages (session_id, role, content, cost_usd) VALUES (?, ?, ?, ?)",
        (session_id, "assistant", "actual", amount),
    )


def _open_reservation_micro(db) -> int:
    now = datetime.now(timezone.utc).isoformat()
    rows = db._execute(
        "SELECT COALESCE(SUM(amount_micro), 0) FROM budget_reservations WHERE expires_at > ?",
        (now,),
    )
    return int(rows[0][0] or 0)


def _allowed_with_small_spend(session_id: str, cap: float, estimate: float, actual: float) -> int:
    import backend.database as db

    allowed = 0
    while True:
        try:
            token = BudgetGuard.check(session_id, estimate)
        except BudgetExceededError:
            break
        try:
            _record_spend(db, session_id, actual)
            allowed += 1
        finally:
            BudgetGuard.release(token)
        if allowed > 80:
            break
    return allowed


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_budget_check_allows_many_calls_when_actual_spend_is_small(db_kind: str) -> None:
    import backend.database as db

    with _backend(db_kind):
        session_id = f"budget_small_{db_kind}"
        _set_session_daily_cap(db, session_id, 0.05)
        allowed = _allowed_with_small_spend(session_id, 0.05, 0.01, 0.001)
        assert allowed == 41, f"backend={db_kind} allowed={allowed}"
        assert _open_reservation_micro(db) == 0
        assert not db.db_is_down()


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_budget_check_releases_reservation_when_call_fails(db_kind: str) -> None:
    import backend.database as db

    with _backend(db_kind):
        session_id = f"budget_fail_{db_kind}"
        _set_session_daily_cap(db, session_id, 0.05)
        for _ in range(10):
            token = BudgetGuard.check(session_id, 0.01)
            try:
                raise RuntimeError("llm failed")
            except RuntimeError:
                pass
            finally:
                BudgetGuard.release(token)
        token = BudgetGuard.check(session_id, 0.01)
        BudgetGuard.release(token)
        assert _open_reservation_micro(db) == 0
        assert not db.db_is_down()


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_budget_global_cap_allows_many_calls_when_actual_spend_is_small(db_kind: str) -> None:
    import backend.database as db

    with _backend(db_kind):
        session_id = f"budget_global_small_{db_kind}"
        db._execute("DELETE FROM session_metadata WHERE session_id = ?", (session_id,))
        _set_global_daily_cap(db, 0.05)
        allowed = _allowed_with_small_spend(session_id, 0.05, 0.01, 0.001)
        assert allowed == 41, f"backend={db_kind} allowed={allowed}"
        assert _open_reservation_micro(db) == 0
        assert not db.db_is_down()


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_budget_global_cap_releases_reservation_when_call_fails(db_kind: str) -> None:
    import backend.database as db

    with _backend(db_kind):
        session_id = f"budget_global_fail_{db_kind}"
        db._execute("DELETE FROM session_metadata WHERE session_id = ?", (session_id,))
        _set_global_daily_cap(db, 0.05)
        for _ in range(10):
            token = BudgetGuard.check(session_id, 0.01)
            try:
                raise RuntimeError("llm failed")
            except RuntimeError:
                pass
            finally:
                BudgetGuard.release(token)
        token = BudgetGuard.check(session_id, 0.01)
        BudgetGuard.release(token)
        assert _open_reservation_micro(db) == 0
        assert not db.db_is_down()


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_budget_check_allows_exact_micro_usd_fill(db_kind: str) -> None:
    import backend.database as db

    with _backend(db_kind):
        session_id = f"budget_micro_{db_kind}"
        _set_session_daily_cap(db, session_id, 0.30)
        allowed = 0
        for _ in range(40):
            try:
                token = BudgetGuard.check(session_id, 0.01)
            except BudgetExceededError:
                break
            BudgetGuard.release(token)
            _record_spend(db, session_id, 0.01)
            allowed += 1
        assert allowed == 30, f"backend={db_kind} allowed={allowed}"
        with pytest.raises(BudgetExceededError):
            BudgetGuard.check(session_id, 0.01)
        assert _open_reservation_micro(db) == 0
        assert not db.db_is_down()


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_budget_stale_reservations_do_not_count_toward_cap(db_kind: str) -> None:
    import backend.database as db

    with _backend(db_kind):
        session_id = f"budget_ttl_{db_kind}"
        _set_session_daily_cap(db, session_id, 0.01)
        BudgetGuard.check(session_id, 0.01)
        db._execute(
            "UPDATE budget_reservations SET expires_at = ?",
            ("2000-01-01T00:00:00+00:00",),
        )
        token = BudgetGuard.check(session_id, 0.01)
        BudgetGuard.release(token)
        assert _open_reservation_micro(db) == 0
        assert not db.db_is_down()


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_budget_reserve_release_concurrency_returns_to_zero(db_kind: str) -> None:
    import backend.database as db

    with _backend(db_kind):
        session_id = f"budget_rr_{db_kind}"
        cap = 0.10
        estimate = 0.01
        _set_session_daily_cap(db, session_id, cap)
        inflight = {"n": 0, "max": 0}
        lock = threading.Lock()

        def _once():
            try:
                token = BudgetGuard.check(session_id, estimate)
            except BudgetExceededError:
                return "exceeded"
            with lock:
                inflight["n"] += 1
                inflight["max"] = max(inflight["max"], inflight["n"])
            try:
                time.sleep(0.01)
                return "ok"
            finally:
                with lock:
                    inflight["n"] -= 1
                BudgetGuard.release(token)

        results = _run_barrier(N_WORKERS, _once)
        ok = results.count("ok")
        exceeded = results.count("exceeded")
        counts = f"backend={db_kind} ok={ok} exceeded={exceeded} max={inflight['max']}"
        assert ok + exceeded == N_WORKERS, counts
        assert inflight["max"] * estimate <= cap + 1e-9, counts
        assert inflight["n"] == 0, counts
        assert _open_reservation_micro(db) == 0, counts
        assert not db.db_is_down()


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_budget_concurrent_recorded_spend_never_exceeds_cap(db_kind: str) -> None:
    import backend.database as db

    with _backend(db_kind):
        session_id = f"budget_spend_rr_{db_kind}"
        cap = 0.10
        estimate = 0.01
        actual = 0.01
        _set_session_daily_cap(db, session_id, cap)

        def _once():
            try:
                token = BudgetGuard.check(session_id, estimate)
            except BudgetExceededError:
                return "exceeded"
            try:
                _record_spend(db, session_id, actual)
                return "ok"
            finally:
                BudgetGuard.release(token)

        results = _run_barrier(N_WORKERS, _once)
        ok = results.count("ok")
        exceeded = results.count("exceeded")
        rows = db._execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM messages WHERE session_id = ?",
            (session_id,),
        )
        spent = float(rows[0][0] or 0)
        counts = f"backend={db_kind} ok={ok} exceeded={exceeded} spent={spent}"
        assert ok + exceeded == N_WORKERS, counts
        assert spent <= cap + 1e-9, counts
        assert ok * actual <= cap + 1e-9, counts
        assert _open_reservation_micro(db) == 0, counts
        assert not db.db_is_down()


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_skill_install_conflict_is_not_reported_installed(db_kind: str) -> None:
    import backend.database as db
    from backend.marketplace.lifecycle import SkillInstallConflict

    with _backend(db_kind):
        skill_id = f"skill_conflict_{db_kind}"
        LifecycleManager.upsert_skill(
            MarketplaceSkillManifest(
                id=skill_id,
                name=skill_id,
                display_name="Conflict install",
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
        db._execute(
            "INSERT INTO marketplace_installations (id, skill_id, status) VALUES (?, ?, ?)",
            (f"{skill_id}_legacy", skill_id, "active"),
        )
        with pytest.raises(SkillInstallConflict):
            LifecycleManager.install_skill(skill_id)
        skill = LifecycleManager.get_skill(skill_id)
        assert skill is not None
        assert skill["is_installed"] is False
        assert "claimed" not in skill
        assert not db.db_is_down()


def test_skill_install_api_conflict_is_409() -> None:
    from fastapi.testclient import TestClient

    from backend.auth import create_session
    from backend.main import app
    from backend.marketplace.lifecycle import SkillInstallConflict

    client = TestClient(app)
    token = create_session()
    headers = {"Authorization": f"Bearer {token}"}

    def _conflict(_skill_id: str):
        raise SkillInstallConflict("legacy_skill")

    import backend.marketplace.lifecycle as life

    original = life.LifecycleManager.install_skill
    life.LifecycleManager.install_skill = staticmethod(_conflict)
    try:
        res = client.post("/api/marketplace/skills/legacy_skill/install", headers=headers)
    finally:
        life.LifecycleManager.install_skill = original
    assert res.status_code == 409
    assert res.json()["detail"] == "already installed"


def test_unique_skill_index_skip_logs_count(caplog: pytest.LogCaptureFixture) -> None:
    import backend.database as db

    db._execute("DELETE FROM marketplace_installations")
    try:
        db._execute("DROP INDEX IF EXISTS idx_marketplace_installations_skill_id")
    except Exception:
        pass
    db._execute(
        "INSERT INTO marketplace_installations (id, skill_id, status) VALUES (?, ?, ?)",
        ("dup_a", "dup_skill", "active"),
    )
    db._execute(
        "INSERT INTO marketplace_installations (id, skill_id, status) VALUES (?, ?, ?)",
        ("dup_b", "dup_skill", "active"),
    )
    caplog.set_level(logging.WARNING)
    backend = db._get_backend()
    with backend.connect() as conn:
        db.install_atomic_state_schema(conn.cursor())
        conn.commit()
    joined = "\n".join(r.message for r in caplog.records)
    assert "duplicate_skill_id_groups=1" in joined
    assert "dup_skill" not in joined
    assert "dup_a" not in joined
