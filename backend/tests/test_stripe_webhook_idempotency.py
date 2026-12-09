"""Stripe webhook deliveries apply checkout and onboarding once.

Reference key is the Checkout Session id (``reference_id``). Stripe redelivery
keeps that id, and purchase rows already store it. The event id is also stable,
but it is not what existing ledger rows use.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import threading
import time

import pytest
from starlette.requests import Request

from backend.tests.test_atomic_state_transitions import (
    DB_KINDS,
    N_WORKERS,
    _backend,
    _run_barrier,
)

ROUNDS = 10
INDEX = "idx_marketplace_ledger_stripe_reference"
REF_MARKER = "cs_do_not_log_ref"
USER_MARKER = "person_do_not_log"


@pytest.fixture
def webhook_secret(monkeypatch: pytest.MonkeyPatch) -> str:
    secret = secrets.token_hex(16)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", secret)
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    return secret


def _sign(payload: bytes, secret: str) -> str:
    stamp = int(time.time())
    mac = hmac.new(
        secret.encode(),
        f"{stamp}.{payload.decode()}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"t={stamp},v1={mac}"


def _checkout_event(event_id: str, session_id: str, user: str, skill: str, cents: int = 500) -> dict:
    return {
        "id": event_id,
        "object": "event",
        "type": "checkout.session.completed",
        "created": 1_700_000_000,
        "data": {
            "object": {
                "id": session_id,
                "object": "checkout.session",
                "client_reference_id": f"{user}::{skill}",
                "amount_total": cents,
            }
        },
    }


def _account_event(event_id: str, account_id: str, charges_enabled: bool, created: int) -> dict:
    return {
        "id": event_id,
        "object": "event",
        "type": "account.updated",
        "created": created,
        "data": {
            "object": {
                "id": account_id,
                "object": "account",
                "charges_enabled": charges_enabled,
            }
        },
    }


def _deliver(event: dict, secret: str):
    from backend.main import stripe_webhook_api

    payload = json.dumps(event).encode()
    sent = {"done": False}

    async def receive():
        if sent["done"]:
            return {"type": "http.disconnect"}
        sent["done"] = True
        return {"type": "http.request", "body": payload, "more_body": False}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/marketplace/stripe/webhook",
        "raw_path": b"/api/marketplace/stripe/webhook",
        "query_string": b"",
        "headers": [
            (b"host", b"test"),
            (b"content-type", b"application/json"),
            (b"stripe-signature", _sign(payload, secret).encode()),
        ],
        "client": ("127.0.0.1", 5000),
        "server": ("test", 80),
    }
    return asyncio.run(stripe_webhook_api(Request(scope, receive)))


def _post(event: dict, secret: str, *, signature: str | None = None):
    from fastapi.testclient import TestClient

    from backend.main import app

    payload = json.dumps(event).encode()
    header = signature if signature is not None else _sign(payload, secret)
    with TestClient(app) as client:
        return client.post(
            "/api/marketplace/stripe/webhook",
            content=payload,
            headers={"stripe-signature": header, "content-type": "application/json"},
        )


def _index_present(db) -> bool:
    backend = db._get_backend()
    if isinstance(backend, db.PostgresBackend):
        rows = db._execute(
            "SELECT 1 FROM pg_indexes WHERE indexname = ?",
            (INDEX,),
        )
    else:
        rows = db._execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?",
            (INDEX,),
        )
    return bool(rows)


def _has_column(db, table: str, column: str) -> bool:
    backend = db._get_backend()
    if isinstance(backend, db.PostgresBackend):
        rows = db._execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = ? AND column_name = ?",
            (table, column),
        )
    else:
        rows = db._execute(f"PRAGMA table_info({table})")
        return any(r[1] == column for r in rows)
    return bool(rows)


def _skill(db, skill_id: str) -> None:
    _ready(db)
    db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill_id,))
    db._execute(
        "INSERT INTO marketplace_skills (id, name, display_name, is_installed) VALUES (?, ?, ?, 0) "
        "ON CONFLICT(id) DO UPDATE SET is_installed = 0",
        (skill_id, skill_id, skill_id),
    )


def _developer(db, account_id: str) -> None:
    _ready(db)
    db._execute(
        "DELETE FROM marketplace_developers WHERE stripe_account_id = ? OR developer_id = ?",
        (account_id, f"dev_{account_id}"),
    )
    db._execute(
        "INSERT INTO marketplace_developers (developer_id, stripe_account_id, onboarding_complete) "
        "VALUES (?, ?, 0)",
        (f"dev_{account_id}", account_id),
    )


def _ledger_count(db, reference_id: str) -> int:
    rows = db._execute(
        "SELECT COUNT(*) FROM marketplace_ledger WHERE reference_id = ?",
        (reference_id,),
    )
    return int(rows[0][0])


def _installed(db, skill_id: str) -> int:
    rows = db._execute(
        "SELECT COALESCE(is_installed, 0) FROM marketplace_skills WHERE id = ?",
        (skill_id,),
    )
    return int(rows[0][0])


def _ready(db) -> None:
    db._execute(
        "DELETE FROM marketplace_ledger WHERE provider = 'stripe' AND transaction_type = 'purchase' "
        "AND (reference_id LIKE 'cs_%' OR reference_id LIKE 'cs_do_not_log%')"
    )
    backend = db._get_backend()
    with backend.connect() as conn:
        db.install_stripe_webhook_schema(conn.cursor())
        conn.commit()


def _onboarding(db, account_id: str) -> int:
    rows = db._execute(
        "SELECT COALESCE(onboarding_complete, 0) FROM marketplace_developers WHERE stripe_account_id = ?",
        (account_id,),
    )
    return int(rows[0][0])


def _install_abort_trigger(db) -> None:
    if isinstance(db._get_backend(), db.PostgresBackend):
        db._execute(
            """
            CREATE OR REPLACE FUNCTION abort_stripe_install_test()
            RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'install blocked';
            END $$
            """
        )
        db._execute("DROP TRIGGER IF EXISTS abort_stripe_install_test ON marketplace_skills")
        db._execute(
            """
            CREATE TRIGGER abort_stripe_install_test
            BEFORE UPDATE ON marketplace_skills
            FOR EACH ROW EXECUTE PROCEDURE abort_stripe_install_test()
            """
        )
        return
    db._execute("DROP TRIGGER IF EXISTS abort_stripe_install_test")
    db._execute(
        """
        CREATE TRIGGER abort_stripe_install_test
        BEFORE UPDATE ON marketplace_skills
        BEGIN
            SELECT RAISE(ABORT, 'install blocked');
        END
        """
    )


def _drop_abort_trigger(db) -> None:
    if isinstance(db._get_backend(), db.PostgresBackend):
        db._execute("DROP TRIGGER IF EXISTS abort_stripe_install_test ON marketplace_skills")
        db._execute("DROP FUNCTION IF EXISTS abort_stripe_install_test()")
        return
    db._execute("DROP TRIGGER IF EXISTS abort_stripe_install_test")


def test_checkout_reference_with_extra_delimiter_is_ignored(webhook_secret: str) -> None:
    import backend.database as db

    session_id = "cs_delim_extra"
    event = _checkout_event("evt_delim_extra", session_id, "buyer::a", "skill_delim_extra")
    result = _deliver(event, webhook_secret)
    assert result["status"] == "success"
    assert _ledger_count(db, session_id) == 0


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_checkout_replay_is_one_ledger_row_and_one_install(db_kind: str, webhook_secret: str) -> None:
    import backend.database as db

    skill = f"skill_replay_{db_kind}"
    session_id = f"cs_replay_{db_kind}"
    event = _checkout_event("evt_replay_same", session_id, "user_replay", skill)
    with _backend(db_kind):
        _skill(db, skill)
        first = _post(event, webhook_secret)
        second = _post(event, webhook_secret)
        assert first.status_code == 200
        assert second.status_code == 200
        assert first.json() == second.json() == {"status": "success"}
        assert _ledger_count(db, session_id) == 1
        stored = db._execute(
            "SELECT reference_id, amount_usd, user_id FROM marketplace_ledger WHERE reference_id = ?",
            (session_id,),
        )
        assert stored[0][0] == session_id
        assert float(stored[0][1]) == 5.0
        assert stored[0][2] == "user_replay"
        assert _installed(db, skill) == 1
        assert not db.db_is_down()
        db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill,))


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_same_checkout_session_with_two_event_ids_is_one_row(db_kind: str, webhook_secret: str) -> None:
    import backend.database as db

    skill = f"skill_session_{db_kind}"
    session_id = f"cs_one_session_{db_kind}"
    with _backend(db_kind):
        _skill(db, skill)
        first = _deliver(_checkout_event("evt_a", session_id, "user_replay", skill), webhook_secret)
        second = _deliver(_checkout_event("evt_b", session_id, "user_replay", skill), webhook_secret)
        assert first == second == {"status": "success"}
        assert _ledger_count(db, session_id) == 1
        assert _installed(db, skill) == 1
        assert not db.db_is_down()
        db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill,))


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_checkout_concurrent_delivery_one_row(db_kind: str, webhook_secret: str) -> None:
    assert N_WORKERS >= 20
    import backend.database as db

    skill = f"skill_conc_{db_kind}"
    with _backend(db_kind):
        _skill(db, skill)
        for round_i in range(ROUNDS):
            session_id = f"cs_conc_{db_kind}_{round_i}"
            event = _checkout_event(f"evt_conc_{db_kind}_{round_i}", session_id, "user_conc", skill)
            results = _run_barrier(N_WORKERS, lambda e=event: _deliver(e, webhook_secret))
            assert len(results) == N_WORKERS
            assert all(body == {"status": "success"} for body in results)
            assert _ledger_count(db, session_id) == 1
            assert _installed(db, skill) == 1
            assert not db.db_is_down()
        db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill,))


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_lost_checkout_insert_does_not_install(db_kind: str) -> None:
    import backend.database as db

    skill = f"skill_lost_{db_kind}"
    session_id = f"cs_lost_{db_kind}"
    with _backend(db_kind):
        _skill(db, skill)
        db._execute(
            "INSERT INTO marketplace_ledger (user_id, skill_id, amount_usd, transaction_type, provider, reference_id) "
            "VALUES (?, ?, ?, 'purchase', 'stripe', ?)",
            ("user_lost", skill, 5.0, session_id),
        )
        won = db.db_apply_stripe_checkout(session_id, "user_lost", skill, 5.0)
        assert won is False
        assert _ledger_count(db, session_id) == 1
        assert _installed(db, skill) == 0
        assert not db.db_is_down()
        db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill,))


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_checkout_ledger_and_install_are_one_transaction(db_kind: str) -> None:
    import backend.database as db

    skill = f"skill_atomic_{db_kind}"
    session_id = f"cs_atomic_{db_kind}"
    with _backend(db_kind):
        _skill(db, skill)
        _install_abort_trigger(db)
        try:
            with pytest.raises(Exception) as raised:
                db.db_apply_stripe_checkout(session_id, "user_atomic", skill, 4.0)
            assert "install blocked" in str(raised.value).lower()
            assert _ledger_count(db, session_id) == 0
            assert _installed(db, skill) == 0
            assert not db.db_is_down()
        finally:
            _drop_abort_trigger(db)


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_unique_conflict_does_not_open_breaker(db_kind: str) -> None:
    import backend.database as db

    skill = f"skill_unique_{db_kind}"
    session_id = f"cs_unique_{db_kind}"
    with _backend(db_kind):
        _skill(db, skill)
        assert db.db_apply_stripe_checkout(session_id, "user_unique", skill, 2.0) is True
        assert db.db_apply_stripe_checkout(session_id, "user_unique", skill, 2.0) is False
        assert _ledger_count(db, session_id) == 1
        with pytest.raises(Exception) as raised:
            db._execute(
                "INSERT INTO marketplace_ledger (user_id, skill_id, amount_usd, transaction_type, provider, reference_id) "
                "VALUES (?, ?, ?, 'purchase', 'stripe', ?)",
                ("user_unique", skill, 2.0, session_id),
            )
        assert db._is_unique_violation(raised.value)
        assert not db.db_is_down()
        assert _ledger_count(db, session_id) == 1
        db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill,))


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_account_updated_replay_and_ordering(db_kind: str, webhook_secret: str) -> None:
    """Equal timestamps cannot be ordered: the first applied state sticks.

    A missing ``created`` cannot be ordered either, so a later disable is not applied.
    """
    import backend.database as db

    account_id = f"acct_order_{db_kind}"
    with _backend(db_kind):
        _developer(db, account_id)
        assert db.db_apply_stripe_account_updated(account_id, True, 100) == 1
        assert db.db_apply_stripe_account_updated(account_id, True, 100) == 0
        assert _onboarding(db, account_id) == 1
        assert db.db_apply_stripe_account_updated(account_id, False, 50) == 0
        assert _onboarding(db, account_id) == 1
        assert db.db_apply_stripe_account_updated(account_id, False, 100) == 0
        assert _onboarding(db, account_id) == 1
        assert db.db_apply_stripe_account_updated(account_id, False, 200) == 1
        assert _onboarding(db, account_id) == 0
        assert db.db_apply_stripe_account_updated(account_id, True, 150) == 0
        assert _onboarding(db, account_id) == 0

        _developer(db, account_id)
        enabled = _account_event("evt_on_1", account_id, True, 300)
        first = _post(enabled, webhook_secret)
        second = _post(enabled, webhook_secret)
        assert first.status_code == second.status_code == 200
        assert first.json() == second.json() == {"status": "success"}
        assert _onboarding(db, account_id) == 1
        older = _post(_account_event("evt_on_old", account_id, False, 100), webhook_secret)
        assert older.status_code == 200
        assert older.json() == {"status": "success"}
        assert _onboarding(db, account_id) == 1
        missing = {
            "id": "evt_on_missing",
            "object": "event",
            "type": "account.updated",
            "created": 400,
            "data": {"object": {"id": account_id, "object": "account"}},
        }
        omitted = _post(missing, webhook_secret)
        assert omitted.status_code == 200
        assert omitted.json() == {"status": "success"}
        assert _onboarding(db, account_id) == 1
        assert not db.db_is_down()
        db._execute(
            "DELETE FROM marketplace_developers WHERE stripe_account_id = ?",
            (account_id,),
        )


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_account_updated_concurrent_delivery(db_kind: str, webhook_secret: str) -> None:
    assert N_WORKERS >= 20
    import backend.database as db

    with _backend(db_kind):
        for round_i in range(ROUNDS):
            account_id = f"acct_conc_{db_kind}_{round_i}"
            _developer(db, account_id)
            event = _account_event(f"evt_acct_{db_kind}_{round_i}", account_id, True, 5_000 + round_i)
            results = _run_barrier(N_WORKERS, lambda e=event: _deliver(e, webhook_secret))
            assert len(results) == N_WORKERS
            assert all(body == {"status": "success"} for body in results)
            assert _onboarding(db, account_id) == 1
            assert db.db_apply_stripe_account_updated(account_id, True, 5_000 + round_i) == 0
            assert not db.db_is_down()

            mixed = f"acct_mixed_{db_kind}_{round_i}"
            _developer(db, mixed)
            lock = threading.Lock()
            seq = {"n": 0}

            def _mixed():
                with lock:
                    i = seq["n"]
                    seq["n"] += 1
                if i % 2 == 0:
                    return db.db_apply_stripe_account_updated(mixed, False, 100)
                return db.db_apply_stripe_account_updated(mixed, True, 200)

            _run_barrier(N_WORKERS, _mixed)
            assert _onboarding(db, mixed) == 1
            assert not db.db_is_down()
            db._execute(
                "DELETE FROM marketplace_developers WHERE stripe_account_id IN (?, ?)",
                (account_id, mixed),
            )


def test_bad_signature_is_still_rejected(webhook_secret: str) -> None:
    from fastapi import HTTPException

    event = _checkout_event("evt_bad", "cs_bad", "user_bad", "skill_bad")
    response = _post(event, webhook_secret, signature="t=1,v1=deadbeef")
    assert response.status_code == 400
    assert response.json() == {"detail": "invalid signature"}
    assert "payload" not in response.text.lower()
    with pytest.raises(HTTPException) as raised:
        _deliver(event, "not-the-secret")
    assert raised.value.status_code == 400
    assert raised.value.detail == "invalid signature"


def test_missing_webhook_secret_returns_503(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    import backend.main as main_mod

    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    main_mod._stripe_webhook_secret_warned = False
    caplog.set_level(logging.WARNING, logger="hermes.main")
    caplog.clear()
    event = _checkout_event("evt_no_secret", "cs_no_secret", "user_no_secret", "skill_no_secret")
    first = _post(event, "unused")
    second = _post(event, "unused")
    assert first.status_code == second.status_code == 503
    assert first.json() == second.json() == {"status": "unavailable"}
    blob = first.text + second.text
    assert "secret" not in blob.lower()
    assert "configured" not in blob.lower()
    warnings = [r.message for r in caplog.records if r.levelno >= logging.WARNING and "stripe webhook" in r.message]
    assert len(warnings) == 1


def test_signed_malformed_event_writes_nothing(webhook_secret: str, caplog: pytest.LogCaptureFixture) -> None:
    import backend.database as db

    skill = "skill_malformed"
    session_id = "cs_malformed"
    account_id = "acct_malformed"
    with _backend("sqlite"):
        _skill(db, skill)
        _developer(db, account_id)
        caplog.set_level(logging.WARNING, logger="hermes.main")
        caplog.clear()
        missing_type = {"id": "evt_no_type", "object": "event", "data": {"object": {}}}
        null_amount = _checkout_event("evt_null_amount", session_id, USER_MARKER, skill)
        null_amount["data"]["object"]["amount_total"] = None
        bad_created = _account_event("evt_bad_created", account_id, True, 10)
        bad_created["created"] = "not-a-number"
        for event in (missing_type, null_amount, bad_created):
            response = _post(event, webhook_secret)
            assert response.status_code == 200
            assert response.json() == {"status": "success"}
        assert _ledger_count(db, session_id) == 0
        assert _onboarding(db, account_id) == 0
        blob = "\n".join(r.getMessage() for r in caplog.records)
        assert "evt_no_type" in blob
        assert "evt_null_amount" in blob
        assert "checkout.session.completed" in blob
        assert "evt_bad_created" in blob
        assert "account.updated" in blob
        assert USER_MARKER not in blob
        assert "not-a-number" not in blob
        assert session_id not in blob
        db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill,))
        db._execute("DELETE FROM marketplace_developers WHERE stripe_account_id = ?", (account_id,))


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_schema_index_when_references_are_unique(db_kind: str) -> None:
    import backend.database as db

    with _backend(db_kind):
        db._execute(
            "DELETE FROM marketplace_ledger WHERE transaction_type = 'purchase' AND provider = 'stripe'"
        )
        db._execute(f"DROP INDEX IF EXISTS {INDEX}")
        db.init_db()
        assert _index_present(db)
        assert _has_column(db, "marketplace_developers", "stripe_event_created")
        db._execute(
            "INSERT INTO marketplace_ledger (user_id, skill_id, amount_usd, transaction_type, provider, reference_id) "
            "VALUES (?, ?, ?, 'usage', 'stripe', 'pending')",
            ("user_usage", "skill_usage", 1.0),
        )
        db._execute(
            "INSERT INTO marketplace_ledger (user_id, skill_id, amount_usd, transaction_type, provider, reference_id) "
            "VALUES (?, ?, ?, 'usage', 'stripe', 'pending')",
            ("user_usage", "skill_usage", 1.0),
        )
        db._execute(
            "INSERT INTO marketplace_ledger (user_id, skill_id, amount_usd, transaction_type, provider, reference_id) "
            "VALUES (?, ?, ?, 'free_grant', 'noop', 'free_tier')",
            ("user_free", "skill_free", 0.0),
        )
        db._execute(
            "INSERT INTO marketplace_ledger (user_id, skill_id, amount_usd, transaction_type, provider, reference_id) "
            "VALUES (?, ?, ?, 'free_grant', 'noop', 'free_tier')",
            ("user_free", "skill_free", 0.0),
        )
        assert not db.db_is_down()
        db._execute("DELETE FROM marketplace_ledger WHERE skill_id IN (?, ?)", ("skill_usage", "skill_free"))


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_schema_skips_index_when_duplicate_references_exist(
    db_kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    import backend.database as db

    with _backend(db_kind):
        db._execute(f"DROP INDEX IF EXISTS {INDEX}")
        for ref in (f"{REF_MARKER}_a", f"{REF_MARKER}_b"):
            for i in range(2):
                db._execute(
                    "INSERT INTO marketplace_ledger (user_id, skill_id, amount_usd, transaction_type, provider, reference_id) "
                    "VALUES (?, ?, ?, 'purchase', 'stripe', ?)",
                    (f"{USER_MARKER}_{i}", "skill_do_not_log", 1.0, ref),
                )
        caplog.set_level(logging.WARNING)
        caplog.clear()
        db._stripe_reference_skip_logged = False
        db.init_db()
        db.init_db()
        assert not _index_present(db)
        assert _has_column(db, "marketplace_developers", "stripe_event_created")
        matches = [r.message for r in caplog.records if "duplicate_reference_groups=" in r.message]
        assert matches == ["marketplace_ledger unique reference index skipped; duplicate_reference_groups=2"]
        blob = "\n".join(r.getMessage() for r in caplog.records)
        assert REF_MARKER not in blob
        assert USER_MARKER not in blob
        assert "skill_do_not_log" not in blob
        assert not db.db_is_down()
        db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", ("skill_do_not_log",))
        db.init_db()
        assert _index_present(db)


class _RaceCursor:
    """Count says no duplicates, then index creation hits a unique violation."""

    def __init__(self) -> None:
        self.sql = ""
        self.counts: list[int] = []

    def execute(self, sql: str, _params=None) -> None:
        self.sql = sql
        if "CREATE UNIQUE INDEX" in sql and "idx_marketplace_ledger_stripe_reference" in sql:
            raise UniqueViolation("unique constraint")

    def fetchone(self):
        if "duplicate_reference_groups" not in self.sql:
            return None
        # First read is the pre-check. The next read is the post-failure recount.
        value = 0 if not self.counts else 2
        self.counts.append(value)
        return (value,)

    def fetchall(self):
        if "table_info" in self.sql.lower() or "information_schema.columns" in self.sql.lower():
            return [(0, "stripe_event_created", "bigint")]
        return []


class UniqueViolation(Exception):
    pass


def test_index_race_warning_recounts_duplicates(caplog: pytest.LogCaptureFixture) -> None:
    import backend.database as db

    cursor = _RaceCursor()
    previous = db._stripe_reference_skip_logged
    db._stripe_reference_skip_logged = False
    caplog.set_level(logging.WARNING, logger="hermes.database")
    caplog.clear()
    try:
        db.install_stripe_webhook_schema(cursor)
        db.install_stripe_webhook_schema(cursor)
    finally:
        db._stripe_reference_skip_logged = previous
    matches = [r.getMessage() for r in caplog.records if "duplicate_reference_groups=" in r.getMessage()]
    assert matches == ["marketplace_ledger unique reference index skipped; duplicate_reference_groups=2"]
    assert len(cursor.counts) >= 2
    assert "duplicate_reference_groups=0" not in matches[0]
