"""Signed Stripe webhook bodies with bad fields do not write or 500.

Signature verification still runs. A bad field after that is a no-op with HTTP 200.
Database outages stay 5xx.
"""

from __future__ import annotations

import logging

import pytest

from backend.tests.test_atomic_state_transitions import DB_KINDS, _backend
from backend.tests.test_stripe_webhook_idempotency import (
    _account_event,
    _checkout_event,
    _developer,
    _installed,
    _ledger_count,
    _onboarding,
    _post,
    _skill,
    webhook_secret,
)

USER_MARKER = "user_do_not_log"
ACCOUNT_MARKER = "acct_do_not_log"
AMOUNT_MARKER = 4242424242

CREATED_BAD = (
    "infinity",
    "nan",
    "scientific",
    "string",
    "fraction",
    "integral_float",
    "bool",
    "above_bigint",
    "below_bigint",
)

BAD_AMOUNTS = (
    "negative",
    "fraction",
    "integral_float",
    "infinity",
    "nan",
    "scientific",
    "string",
    "null",
    "bool",
    "huge",
)


def _set_created(event: dict, case: str) -> None:
    if case == "infinity":
        event["created"] = float("inf")
    elif case == "nan":
        event["created"] = float("nan")
    elif case == "scientific":
        event["created"] = 1e30
    elif case == "string":
        event["created"] = "not-a-timestamp"
    elif case == "fraction":
        event["created"] = 1.5
    elif case == "integral_float":
        event["created"] = 1_700_000_000.0
    elif case == "bool":
        event["created"] = True
    elif case == "above_bigint":
        event["created"] = 2**63
    elif case == "below_bigint":
        event["created"] = -2**63 - 1
    else:
        raise AssertionError(case)


def _set_amount(event: dict, case: str) -> None:
    session = event["data"]["object"]
    if case == "negative":
        session["amount_total"] = -1
    elif case == "fraction":
        session["amount_total"] = 10.5
    elif case == "integral_float":
        session["amount_total"] = 500.0
    elif case == "infinity":
        session["amount_total"] = float("inf")
    elif case == "nan":
        session["amount_total"] = float("nan")
    elif case == "scientific":
        session["amount_total"] = 1e30
    elif case == "string":
        session["amount_total"] = "500"
    elif case == "null":
        session["amount_total"] = None
    elif case == "bool":
        session["amount_total"] = True
    elif case == "huge":
        session["amount_total"] = 10**400
    else:
        raise AssertionError(case)


def _warnings(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    )


@pytest.mark.parametrize("db_kind", DB_KINDS)
@pytest.mark.parametrize("case", CREATED_BAD)
@pytest.mark.parametrize("kind", ("checkout", "account"))
def test_bad_created_is_noop(
    db_kind: str,
    case: str,
    kind: str,
    webhook_secret: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import backend.database as db

    event_id = f"evt_created_{kind}_{case}_{db_kind}"
    skill = f"skill_created_{kind}_{case}_{db_kind}"
    session_id = f"cs_created_{kind}_{case}_{db_kind}"
    account_id = f"{ACCOUNT_MARKER}_{kind}_{case}_{db_kind}"
    if kind == "checkout":
        event = _checkout_event(event_id, session_id, USER_MARKER, skill, cents=AMOUNT_MARKER)
    else:
        event = _account_event(event_id, account_id, True, 100)
    _set_created(event, case)

    caplog.set_level(logging.WARNING, logger="hermes.main")
    caplog.clear()
    with _backend(db_kind):
        if kind == "checkout":
            _skill(db, skill)
        else:
            _developer(db, account_id)
        response = _post(event, webhook_secret)
        assert response.status_code == 200
        assert response.json() == {"status": "success"}
        if kind == "checkout":
            assert _ledger_count(db, session_id) == 0
            assert _installed(db, skill) == 0
        else:
            assert _onboarding(db, account_id) == 0
        blob = _warnings(caplog)
        assert event_id in blob
        assert "not-a-timestamp" not in blob
        assert USER_MARKER not in blob
        assert ACCOUNT_MARKER not in blob
        assert str(AMOUNT_MARKER) not in blob
        for record in caplog.records:
            assert "\n" not in record.getMessage()
            assert "\r" not in record.getMessage()
        assert not db.db_is_down()
        if kind == "checkout":
            db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill,))
        else:
            db._execute(
                "DELETE FROM marketplace_developers WHERE stripe_account_id = ?",
                (account_id,),
            )


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_missing_created_can_still_enable(db_kind: str, webhook_secret: str) -> None:
    import backend.database as db

    account_id = f"acct_missing_created_{db_kind}"
    event = {
        "id": f"evt_missing_created_{db_kind}",
        "object": "event",
        "type": "account.updated",
        "data": {"object": {"id": account_id, "object": "account", "charges_enabled": True}},
    }
    with _backend(db_kind):
        _developer(db, account_id)
        response = _post(event, webhook_secret)
        assert response.status_code == 200
        assert response.json() == {"status": "success"}
        assert _onboarding(db, account_id) == 1
        assert not db.db_is_down()
        db._execute(
            "DELETE FROM marketplace_developers WHERE stripe_account_id = ?",
            (account_id,),
        )


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_bigint_bounds_still_apply(db_kind: str, webhook_secret: str) -> None:
    import backend.database as db

    account_id = f"acct_bounds_{db_kind}"
    with _backend(db_kind):
        _developer(db, account_id)
        low = _post(_account_event(f"evt_low_{db_kind}", account_id, True, -2**63), webhook_secret)
        assert low.status_code == 200
        assert _onboarding(db, account_id) == 1
        high = _post(
            _account_event(f"evt_high_{db_kind}", account_id, False, 2**63 - 1),
            webhook_secret,
        )
        assert high.status_code == 200
        assert high.json() == {"status": "success"}
        assert _onboarding(db, account_id) == 0
        assert not db.db_is_down()
        db._execute(
            "DELETE FROM marketplace_developers WHERE stripe_account_id = ?",
            (account_id,),
        )


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_omitted_amount_total_writes_nothing(db_kind: str, webhook_secret: str) -> None:
    import backend.database as db

    skill = f"skill_omit_amount_{db_kind}"
    session_id = f"cs_omit_amount_{db_kind}"
    event = _checkout_event(f"evt_omit_amount_{db_kind}", session_id, USER_MARKER, skill, cents=500)
    del event["data"]["object"]["amount_total"]
    with _backend(db_kind):
        _skill(db, skill)
        response = _post(event, webhook_secret)
        assert response.status_code == 200
        assert response.json() == {"status": "success"}
        assert _ledger_count(db, session_id) == 0
        assert _installed(db, skill) == 0
        assert not db.db_is_down()
        db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill,))


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_explicit_zero_amount_still_writes(db_kind: str, webhook_secret: str) -> None:
    import backend.database as db

    skill = f"skill_zero_amount_{db_kind}"
    session_id = f"cs_zero_amount_{db_kind}"
    event = _checkout_event(f"evt_zero_amount_{db_kind}", session_id, "user_zero", skill, cents=0)
    with _backend(db_kind):
        _skill(db, skill)
        response = _post(event, webhook_secret)
        assert response.status_code == 200
        assert response.json() == {"status": "success"}
        assert _ledger_count(db, session_id) == 1
        stored = db._execute(
            "SELECT amount_usd FROM marketplace_ledger WHERE reference_id = ?",
            (session_id,),
        )
        assert float(stored[0][0]) == 0.0
        assert _installed(db, skill) == 1
        assert not db.db_is_down()
        db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill,))


@pytest.mark.parametrize("db_kind", DB_KINDS)
@pytest.mark.parametrize("case", BAD_AMOUNTS)
def test_bad_amount_writes_no_ledger_or_install(
    db_kind: str,
    case: str,
    webhook_secret: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import backend.database as db

    skill = f"skill_amount_{case}_{db_kind}"
    session_id = f"cs_amount_{case}_{db_kind}"
    event_id = f"evt_amount_{case}_{db_kind}"
    event = _checkout_event(event_id, session_id, USER_MARKER, skill, cents=500)
    _set_amount(event, case)
    caplog.set_level(logging.WARNING, logger="hermes.main")
    caplog.clear()
    with _backend(db_kind):
        _skill(db, skill)
        response = _post(event, webhook_secret)
        assert response.status_code == 200
        assert response.json() == {"status": "success"}
        assert _ledger_count(db, session_id) == 0
        assert _installed(db, skill) == 0
        blob = _warnings(caplog)
        assert event_id in blob
        assert USER_MARKER not in blob
        assert session_id not in blob
        assert "500" not in blob
        for record in caplog.records:
            assert "\n" not in record.getMessage()
        assert not db.db_is_down()
        db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill,))


@pytest.mark.parametrize("db_kind", DB_KINDS)
@pytest.mark.parametrize(
    ("charges", "start_on", "expect"),
    (
        ("false", 0, 0),
        ("true", 0, 0),
        (1, 0, 0),
        (0, 1, 1),
        ({"bad": True}, 0, 0),
        (True, 0, 1),
        (False, 1, 0),
    ),
)
def test_charges_enabled_must_be_bool(
    db_kind: str,
    charges: object,
    start_on: int,
    expect: int,
    webhook_secret: str,
) -> None:
    import backend.database as db

    account_id = f"acct_charges_{charges!s}_{start_on}_{db_kind}".replace(" ", "_")
    with _backend(db_kind):
        _developer(db, account_id)
        if start_on:
            assert db.db_apply_stripe_account_updated(account_id, True, 10) == 1
        event = _account_event(f"evt_charges_{db_kind}_{start_on}", account_id, True, 50)
        event["data"]["object"]["charges_enabled"] = charges
        response = _post(event, webhook_secret)
        assert response.status_code == 200
        assert response.json() == {"status": "success"}
        assert _onboarding(db, account_id) == expect
        assert not db.db_is_down()
        db._execute(
            "DELETE FROM marketplace_developers WHERE stripe_account_id = ?",
            (account_id,),
        )


@pytest.mark.parametrize("db_kind", DB_KINDS)
@pytest.mark.parametrize("bad_id", (5, ["5"], True, None))
def test_account_id_must_be_str(
    db_kind: str,
    bad_id: object,
    webhook_secret: str,
) -> None:
    import backend.database as db

    # Text "5" would match a numeric id under SQLite affinity.
    account_id = "5"
    with _backend(db_kind):
        db._execute(
            "DELETE FROM marketplace_developers WHERE stripe_account_id = ? OR developer_id = ?",
            (account_id, f"dev_{account_id}_{db_kind}"),
        )
        db._execute(
            "INSERT INTO marketplace_developers (developer_id, stripe_account_id, onboarding_complete) "
            "VALUES (?, ?, 0)",
            (f"dev_{account_id}_{db_kind}", account_id),
        )
        event = _account_event(f"evt_id_{db_kind}", account_id, True, 80)
        event["data"]["object"]["id"] = bad_id
        response = _post(event, webhook_secret)
        assert response.status_code == 200
        assert response.json() == {"status": "success"}
        assert _onboarding(db, account_id) == 0
        assert not db.db_is_down()
        db._execute(
            "DELETE FROM marketplace_developers WHERE stripe_account_id = ?",
            (account_id,),
        )


@pytest.mark.parametrize("db_kind", DB_KINDS)
@pytest.mark.parametrize("bad_id", (12345, 12.5, True))
def test_checkout_session_id_must_be_str(
    db_kind: str,
    bad_id: object,
    webhook_secret: str,
) -> None:
    import backend.database as db

    skill = f"skill_sid_{type(bad_id).__name__}_{db_kind}"
    event = _checkout_event(f"evt_sid_{db_kind}", "cs_unused", USER_MARKER, skill, cents=500)
    event["data"]["object"]["id"] = bad_id
    with _backend(db_kind):
        _skill(db, skill)
        response = _post(event, webhook_secret)
        assert response.status_code == 200
        assert response.json() == {"status": "success"}
        rows = db._execute(
            "SELECT COUNT(*) FROM marketplace_ledger WHERE skill_id = ?",
            (skill,),
        )
        assert int(rows[0][0]) == 0
        assert _installed(db, skill) == 0
        assert not db.db_is_down()
        db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill,))


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_log_escapes_event_type_line_breaks(
    db_kind: str,
    webhook_secret: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import backend.database as db

    skill = f"skill_type_nl_{db_kind}"
    session_id = f"cs_type_nl_{db_kind}"
    event = _checkout_event("evt_type_nl", session_id, USER_MARKER, skill, cents=500)
    event["type"] = "checkout.session.completed\r\nINFO forged_type"
    event["created"] = "not-a-timestamp"
    caplog.set_level(logging.WARNING, logger="hermes.main")
    caplog.clear()
    with _backend(db_kind):
        _skill(db, skill)
        response = _post(event, webhook_secret)
        assert response.status_code == 200
        assert _ledger_count(db, session_id) == 0
        assert _installed(db, skill) == 0
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.levelno >= logging.WARNING and "stripe webhook ignored" in record.getMessage()
        ]
        assert warnings
        for message in warnings:
            assert "\n" not in message
            assert "\r" not in message
            assert "checkout.session.completed" in message
            assert "forged_type" in message
        blob = "\n".join(warnings)
        assert USER_MARKER not in blob
        assert session_id not in blob
        assert "not-a-timestamp" not in blob
        assert not db.db_is_down()


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_log_escapes_event_id_and_type(
    db_kind: str,
    webhook_secret: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import backend.database as db

    nasty_id = "evt_nl\r\nINFO forged_log_line"
    account_id = f"{ACCOUNT_MARKER}_log_{db_kind}"
    skill = f"skill_log_{db_kind}"
    session_id = f"cs_do_not_log_{db_kind}"
    account = _account_event(nasty_id, account_id, True, 10)
    account["created"] = "not-a-timestamp"
    checkout = _checkout_event(nasty_id, session_id, USER_MARKER, skill, cents=AMOUNT_MARKER)
    checkout["data"]["object"]["amount_total"] = None
    caplog.set_level(logging.WARNING, logger="hermes.main")
    caplog.clear()
    with _backend(db_kind):
        _developer(db, account_id)
        _skill(db, skill)
        first = _post(account, webhook_secret)
        second = _post(checkout, webhook_secret)
        assert first.status_code == second.status_code == 200
        assert _onboarding(db, account_id) == 0
        assert _ledger_count(db, session_id) == 0
        assert _installed(db, skill) == 0
        blob = _warnings(caplog)
        assert "account.updated" in blob
        assert "checkout.session.completed" in blob
        assert "evt_nl" in blob
        assert USER_MARKER not in blob
        assert ACCOUNT_MARKER not in blob
        assert session_id not in blob
        assert str(AMOUNT_MARKER) not in blob
        assert "not-a-timestamp" not in blob
        for record in caplog.records:
            message = record.getMessage()
            assert "\n" not in message
            assert "\r" not in message
        assert not any(
            record.getMessage().startswith("INFO forged_log_line") for record in caplog.records
        )
        assert not db.db_is_down()
        db._execute(
            "DELETE FROM marketplace_developers WHERE stripe_account_id = ?",
            (account_id,),
        )
        db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill,))


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_database_error_stays_5xx(db_kind: str, webhook_secret: str) -> None:
    import backend.database as db
    from fastapi.testclient import TestClient

    from backend.main import app
    from backend.tests.test_stripe_webhook_idempotency import _sign

    skill = f"skill_dberr_{db_kind}"
    session_id = f"cs_dberr_{db_kind}"
    event = _checkout_event(f"evt_dberr_{db_kind}", session_id, USER_MARKER, skill, cents=500)

    def _down(*_args, **_kwargs):
        raise RuntimeError("disk full")

    with _backend(db_kind):
        _skill(db, skill)
        payload = __import__("json").dumps(event).encode()
        header = _sign(payload, webhook_secret)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("backend.database.db_apply_stripe_checkout", _down)
            with TestClient(app, raise_server_exceptions=False) as client:
                response = client.post(
                    "/api/marketplace/stripe/webhook",
                    content=payload,
                    headers={"stripe-signature": header, "content-type": "application/json"},
                )
        assert response.status_code >= 500
        assert _ledger_count(db, session_id) == 0
        assert _installed(db, skill) == 0
        body = response.text
        assert USER_MARKER not in body
        assert session_id not in body
        assert not db.db_is_down()
        db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill,))
