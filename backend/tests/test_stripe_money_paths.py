"""Payout totals, checkout idempotency, and one Connect account per developer."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from backend.tests.test_atomic_state_transitions import DB_KINDS, _backend

_WORKERS = 8


def _ledger(db, user_id: str, skill_id: str, amount: float, transaction_type: str) -> None:
    db._execute(
        "INSERT INTO marketplace_ledger (user_id, skill_id, amount_usd, transaction_type, provider) "
        "VALUES (?, ?, ?, ?, ?)",
        (user_id, skill_id, amount, transaction_type, "stripe"),
    )


def _skill(db, skill_id: str, author: str, price: float = 10.0) -> None:
    db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill_id,))
    db._execute("DELETE FROM marketplace_skills WHERE id = ?", (skill_id,))
    db._execute(
        "INSERT INTO marketplace_skills (id, name, display_name, author, price_type, price_usd) "
        "VALUES (?, ?, ?, ?, 'paid', ?)",
        (skill_id, skill_id, skill_id, author, price),
    )


def _admin_token() -> str:
    """Postgres migrations may already have another admin, so pin this subject."""
    from backend.auth import create_session, ensure_user

    ensure_user("local-admin", role="admin")
    return create_session()


def _admin_request(token: str) -> Request:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/marketplace/developer/onboard",
        "raw_path": b"/api/marketplace/developer/onboard",
        "query_string": b"",
        "headers": [(b"authorization", f"Bearer {token}".encode())],
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
    }
    return Request(scope)


def _stored_account(db, developer_id: str) -> str | None:
    rows = db._execute(
        "SELECT stripe_account_id FROM marketplace_developers WHERE developer_id = ?",
        (developer_id,),
    )
    if not rows:
        return None
    return rows[0][0]


@pytest.mark.parametrize("db_kind", DB_KINDS)
@pytest.mark.asyncio
async def test_earnings_count_payment_and_purchase_once(db_kind: str) -> None:
    """Mixed ledgers: payment rows stay, purchase rows are added, each row once."""
    from backend.marketplace.payouts import payout_engine

    import backend.database as db

    dev = f"dev_earn_{db_kind}"
    other = f"dev_other_{db_kind}"
    pay_skill = f"skill_pay_{db_kind}"
    buy_skill = f"skill_buy_{db_kind}"
    only_skill = f"skill_only_{db_kind}"
    foreign = f"skill_foreign_{db_kind}"
    user_mix = f"user_mix_{db_kind}"
    user_only = f"user_only_{db_kind}"
    with _backend(db_kind):
        for skill, author in (
            (pay_skill, dev),
            (buy_skill, dev),
            (only_skill, dev),
            (foreign, other),
        ):
            _skill(db, skill, author)
        _ledger(db, user_mix, pay_skill, 10.0, "payment")
        _ledger(db, user_mix, pay_skill, 10.0, "purchase")
        _ledger(db, user_mix, pay_skill, 100.0, "usage")
        _ledger(db, f"user_other_{db_kind}", buy_skill, 20.0, "purchase")
        _ledger(db, user_only, only_skill, 10.0, "payment")
        _ledger(db, user_only, only_skill, 10.0, "payment")
        _ledger(db, user_mix, foreign, 50.0, "payment")
        _ledger(db, user_mix, foreign, 50.0, "purchase")

        earnings = await payout_engine.get_developer_earnings(dev)
        by_skill = {row["skill_id"]: row for row in earnings["skills_breakdown"]}

        assert by_skill[pay_skill]["gross_revenue"] == 20.0
        assert by_skill[pay_skill]["net_earnings"] == 18.0
        assert by_skill[buy_skill]["gross_revenue"] == 20.0
        assert by_skill[buy_skill]["net_earnings"] == 18.0
        assert by_skill[only_skill]["gross_revenue"] == 20.0
        assert by_skill[only_skill]["net_earnings"] == 18.0
        assert foreign not in by_skill
        assert earnings["total_earnings_usd"] == 54.0

        usage = await payout_engine.get_billing_usage(user_mix)
        spent = {row["skill_id"]: row["total_spent_usd"] for row in usage["skills_breakdown"]}
        assert spent[pay_skill] == 20.0
        assert spent[foreign] == 100.0
        assert buy_skill not in spent
        assert usage["total_spent_usd"] == 120.0


@pytest.mark.asyncio
async def test_checkout_idempotency_key_stable_across_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    import stripe

    from backend.marketplace.billing_adapter import StripeBillingAdapter

    import backend.database as db

    skill = "skill_checkout_key"
    author = "dev_checkout_key"
    _skill(db, skill, author, price=12.5)
    db._execute("DELETE FROM marketplace_developers WHERE developer_id = ?", (author,))
    db.db_set_developer_stripe_account(author, "acct_checkout_dest", 1)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_local_not_a_real_key")
    calls: list[dict] = []

    def _create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(id="cs_test_local", url="https://checkout.test/session")

    monkeypatch.setattr(stripe.checkout.Session, "create", _create)
    adapter = StripeBillingAdapter()
    redirect = "https://app.example/return"
    await adapter.create_checkout_session("user_a", skill, redirect, "nonce-a")
    await adapter.create_checkout_session("user_a", skill, redirect, "nonce-a")
    await adapter.create_checkout_session("user_a", skill, redirect, "nonce-b")
    await adapter.create_checkout_session("user_other", skill, redirect, "nonce-a")
    await adapter.create_checkout_session("user_a", skill, redirect)
    await adapter.create_checkout_session("user_a", skill, redirect)

    keys = [call["idempotency_key"] for call in calls]
    assert all(keys)
    assert keys[0] == keys[1]
    assert keys[2] != keys[0]
    assert keys[3] != keys[0]
    assert keys[4] != keys[5]
    assert keys[4] != keys[0]


def test_checkout_api_forwards_request_nonce(monkeypatch: pytest.MonkeyPatch) -> None:
    import stripe
    from fastapi.testclient import TestClient

    from backend.auth import create_session
    from backend.main import app

    import backend.database as db

    skill = "skill_checkout_api"
    author = "dev_checkout_api"
    _skill(db, skill, author)
    db._execute("DELETE FROM marketplace_developers WHERE developer_id = ?", (author,))
    db.db_set_developer_stripe_account(author, "acct_checkout_api", 1)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_local_not_a_real_key")
    calls: list[dict] = []

    def _create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(id="cs_test_api", url="https://checkout.test/api")

    monkeypatch.setattr(stripe.checkout.Session, "create", _create)
    token = create_session()
    headers = {"Authorization": f"Bearer {token}"}
    url = (
        f"/api/marketplace/skills/{skill}/checkout"
        "?redirect_url=https://app.example/return&request_nonce=retry-1"
    )
    with TestClient(app) as client:
        first = client.post(url, headers=headers)
        second = client.post(url, headers=headers)
    assert first.status_code == 200
    assert second.status_code == 200
    assert calls[0]["idempotency_key"]
    assert calls[0]["idempotency_key"] == calls[1]["idempotency_key"]


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_stored_stripe_account_id_is_not_replaced(db_kind: str) -> None:
    import backend.database as db

    dev = f"dev_keep_{db_kind}"
    with _backend(db_kind):
        db._execute("DELETE FROM marketplace_developers WHERE developer_id = ?", (dev,))
        db.db_set_developer_stripe_account(dev, "acct_keep", 1)
        db.db_set_developer_stripe_account(dev, "acct_other", 0)
        rows = db._execute(
            "SELECT stripe_account_id, onboarding_complete FROM marketplace_developers WHERE developer_id = ?",
            (dev,),
        )
        assert rows[0][0] == "acct_keep"
        assert int(rows[0][1]) == 1


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_onboarding_idempotency_key_stable_across_retries(
    db_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stripe

    from backend.main import developer_onboard_api

    import backend.database as db

    dev = f"dev_key_{db_kind}"
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_local_not_a_real_key")
    calls: list[dict] = []

    def _create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(id=f"acct_new_{len(calls)}")

    monkeypatch.setattr(stripe.Account, "create", _create)
    monkeypatch.setattr(
        stripe.AccountLink,
        "create",
        lambda **_kwargs: SimpleNamespace(url="https://connect.test/link"),
    )
    with _backend(db_kind):
        db._execute("DELETE FROM marketplace_developers WHERE developer_id = ?", (dev,))
        token = _admin_token()
        request = _admin_request(token)
        first = asyncio.run(developer_onboard_api(request, developer_id=dev))
        second = asyncio.run(developer_onboard_api(request, developer_id=dev))
        assert first["status"] == "success"
        assert second["status"] == "success"
        assert len(calls) == 1
        assert calls[0]["idempotency_key"]
        stored = _stored_account(db, dev)
        db._execute(
            "UPDATE marketplace_developers SET stripe_account_id = '' WHERE developer_id = ?",
            (dev,),
        )
        asyncio.run(developer_onboard_api(request, developer_id=dev))
        assert len(calls) == 2
        assert calls[1]["idempotency_key"] == calls[0]["idempotency_key"]
        assert _stored_account(db, dev) == "acct_new_2"
        assert stored == "acct_new_1"


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_concurrent_onboarding_creates_one_account(
    db_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stripe

    from backend.main import developer_onboard_api

    import backend.database as db

    dev = f"dev_conc_{db_kind}"
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_local_not_a_real_key")
    created: list[dict] = []
    lock = threading.Lock()
    gate = threading.Event()

    def _create(**kwargs):
        with lock:
            created.append(dict(kwargs))
            n_in = len(created)
        if n_in >= _WORKERS:
            gate.set()
        else:
            gate.wait(0.5)
        return SimpleNamespace(id=f"acct_conc_{n_in}")

    monkeypatch.setattr(stripe.Account, "create", _create)
    monkeypatch.setattr(
        stripe.AccountLink,
        "create",
        lambda **_kwargs: SimpleNamespace(url="https://connect.test/link"),
    )

    with _backend(db_kind):
        db._execute("DELETE FROM marketplace_developers WHERE developer_id = ?", (dev,))
        token = _admin_token()
        errors: list[BaseException] = []
        results: list[dict] = []
        bucket = threading.Lock()

        def _once():
            return asyncio.run(
                developer_onboard_api(_admin_request(token), developer_id=dev)
            )

        start = threading.Barrier(_WORKERS)

        def _worker():
            start.wait(timeout=10)
            try:
                value = _once()
            except Exception as exc:
                with bucket:
                    errors.append(exc)
                return
            with bucket:
                results.append(value)

        threads = [threading.Thread(target=_worker) for _ in range(_WORKERS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert all(not thread.is_alive() for thread in threads)
        assert not errors, errors
        assert len(results) == _WORKERS

        def _code(item: object) -> int:
            if isinstance(item, dict) and item.get("status") == "success":
                return 200
            return int(getattr(item, "status_code", 0) or 0)

        codes = [_code(item) for item in results]
        assert codes.count(200) == 1
        assert codes.count(409) == _WORKERS - 1
        assert len(created) == 1
        assert created[0]["idempotency_key"]
        assert created[0]["metadata"]["developer_id"] == dev
        stored = _stored_account(db, dev)
        assert stored == "acct_conc_1"
        again = asyncio.run(developer_onboard_api(_admin_request(token), developer_id=dev))
        assert again["status"] == "success"
        assert len(created) == 1
        assert _stored_account(db, dev) == stored


def test_checkout_keys_differ_by_authenticated_subject(monkeypatch: pytest.MonkeyPatch) -> None:
    import stripe
    from fastapi.testclient import TestClient

    from backend.auth import create_session, ensure_user
    from backend.main import app

    import backend.database as db

    skill = "skill_subject_key"
    author = "dev_subject_key"
    _skill(db, skill, author)
    db._execute("DELETE FROM marketplace_developers WHERE developer_id = ?", (author,))
    db.db_set_developer_stripe_account(author, "acct_subject", 1)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_local_not_a_real_key")
    calls: list[dict] = []

    def _create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(id="cs_subject", url="https://checkout.test/subject")

    monkeypatch.setattr(stripe.checkout.Session, "create", _create)
    url = (
        f"/api/marketplace/skills/{skill}/checkout"
        "?redirect_url=https://app.example/return&request_nonce=same-nonce"
    )
    with TestClient(app) as client:
        ensure_user("buyer_a", role="admin")
        ensure_user("buyer_b", role="admin")
        first = client.post(url, headers={"Authorization": f"Bearer {create_session(subject='buyer_a')}"})
        second = client.post(url, headers={"Authorization": f"Bearer {create_session(subject='buyer_b')}"})
    assert first.status_code == 200
    assert second.status_code == 200
    assert calls[0]["client_reference_id"] == f"buyer_a::{skill}"
    assert calls[1]["client_reference_id"] == f"buyer_b::{skill}"
    assert calls[0]["idempotency_key"] != calls[1]["idempotency_key"]


def test_checkout_rejects_delimiter_in_subject_or_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    import stripe
    from fastapi.testclient import TestClient

    from backend.auth import create_session, ensure_user
    from backend.main import app

    import backend.database as db

    author = "dev_delim"
    skill = "skill_delim"
    _skill(db, skill, author)
    db.db_set_developer_stripe_account(author, "acct_delim", 1)
    bad_skill = "skill::delim"
    _skill(db, bad_skill, author, price=1.19)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_local_not_a_real_key")
    calls: list[dict] = []

    def _create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(id="cs_delim", url="https://checkout.test/delim")

    monkeypatch.setattr(stripe.checkout.Session, "create", _create)
    with TestClient(app) as client:
        ensure_user("buyer::a", role="admin")
        ensure_user("local-admin", role="admin")
        bad_subject = client.post(
            f"/api/marketplace/skills/{skill}/checkout?redirect_url=https://app.example/return&request_nonce=n1",
            headers={"Authorization": f"Bearer {create_session(subject='buyer::a')}"},
        )
        bad_id = client.post(
            f"/api/marketplace/skills/{bad_skill}/checkout?redirect_url=https://app.example/return&request_nonce=n2",
            headers={"Authorization": f"Bearer {create_session(subject='local-admin')}"},
        )
    assert bad_subject.status_code == 400
    assert bad_id.status_code == 400
    assert calls == []


@pytest.mark.asyncio
async def test_checkout_key_changes_when_display_name_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    import stripe

    from backend.marketplace.billing_adapter import StripeBillingAdapter

    import backend.database as db

    skill = "skill_rename_key"
    author = "dev_rename_key"
    _skill(db, skill, author)
    db._execute("DELETE FROM marketplace_developers WHERE developer_id = ?", (author,))
    db.db_set_developer_stripe_account(author, "acct_rename", 1)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_local_not_a_real_key")
    calls: list[dict] = []

    def _create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(id="cs_rename", url="https://checkout.test/rename")

    monkeypatch.setattr(stripe.checkout.Session, "create", _create)
    adapter = StripeBillingAdapter()
    redirect = "https://app.example/return"
    await adapter.create_checkout_session("buyer", skill, redirect, "nonce-name")
    db._execute("UPDATE marketplace_skills SET display_name = ? WHERE id = ?", ("Renamed Skill", skill))
    await adapter.create_checkout_session("buyer", skill, redirect, "nonce-name")
    assert calls[0]["idempotency_key"] != calls[1]["idempotency_key"]
    names = [
        call["line_items"][0]["price_data"]["product_data"]["name"]
        for call in calls
    ]
    assert names == [skill, "Renamed Skill"]


@pytest.mark.asyncio
async def test_checkout_fee_matches_payout_net(monkeypatch: pytest.MonkeyPatch) -> None:
    """One purchase: checkout application fee equals the payout deduction."""
    import stripe

    from backend.marketplace.billing_adapter import StripeBillingAdapter
    from backend.marketplace.payouts import payout_engine

    import backend.database as db

    skill = "skill_fee_parity"
    author = "dev_fee_parity"
    _skill(db, skill, author, price=1.11)
    db._execute("DELETE FROM marketplace_developers WHERE developer_id = ?", (author,))
    db.db_set_developer_stripe_account(author, "acct_fee", 1)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_local_not_a_real_key")
    monkeypatch.delenv("PLATFORM_FEE_BPS", raising=False)
    calls: list[dict] = []

    def _create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(id="cs_fee", url="https://checkout.test/fee")

    monkeypatch.setattr(stripe.checkout.Session, "create", _create)
    adapter = StripeBillingAdapter()
    await adapter.create_checkout_session("buyer_fee", skill, "https://app.example/return", "nonce-fee")
    unit = calls[0]["line_items"][0]["price_data"]["unit_amount"]
    fee = calls[0]["payment_intent_data"]["application_fee_amount"]
    _ledger(db, "buyer_fee", skill, unit / 100, "purchase")
    earnings = await payout_engine.get_developer_earnings(author)
    gross_cents = int(round(earnings["skills_breakdown"][0]["gross_revenue"] * 100))
    net_cents = int(round(earnings["total_earnings_usd"] * 100))
    assert gross_cents == unit
    assert fee == gross_cents - net_cents
    assert net_cents == unit - fee
    assert unit == 111
    assert fee == 11


def test_platform_fee_bps_rejects_out_of_range(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.marketplace.fees import platform_fee_bps

    monkeypatch.setenv("PLATFORM_FEE_BPS", "10001")
    with pytest.raises(ValueError):
        platform_fee_bps()
    monkeypatch.setenv("PLATFORM_FEE_BPS", "nope")
    with pytest.raises(ValueError):
        platform_fee_bps()
    monkeypatch.setenv("PLATFORM_FEE_BPS", "1000")
    assert platform_fee_bps() == 1000


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_legacy_setter_keeps_account_stored_by_a_later_writer(db_kind: str) -> None:
    import backend.database as db

    dev = f"dev_legacy_{db_kind}"
    with _backend(db_kind):
        db._execute("DELETE FROM marketplace_developers WHERE developer_id = ?", (dev,))
        assert db.db_get_developer_stripe_account(dev) is None
        db.db_set_developer_stripe_account(dev, "acct_new", 0)
        db.db_set_developer_stripe_account(dev, "acct_old", 0)
        assert db.db_get_developer_stripe_account(dev) == "acct_new"

        start = threading.Barrier(2)
        errors: list[BaseException] = []

        def _set(account_id: str) -> None:
            start.wait(timeout=10)
            try:
                db.db_set_developer_stripe_account(dev + "_race", account_id, 0)
            except Exception as exc:
                errors.append(exc)

        db._execute("DELETE FROM marketplace_developers WHERE developer_id = ?", (dev + "_race",))
        threads = [
            threading.Thread(target=_set, args=("acct_race_a",)),
            threading.Thread(target=_set, args=("acct_race_b",)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert not errors, errors
        stored = db.db_get_developer_stripe_account(dev + "_race")
        assert stored in {"acct_race_a", "acct_race_b"}
        db.db_set_developer_stripe_account(dev + "_race", "acct_race_c", 0)
        assert db.db_get_developer_stripe_account(dev + "_race") == stored


@pytest.mark.parametrize("db_kind", DB_KINDS)
def test_stale_connect_claim_can_be_taken(
    db_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stripe

    from backend.main import developer_onboard_api

    import backend.database as db

    dev = f"dev_stale_{db_kind}"
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_local_not_a_real_key")
    calls: list[dict] = []

    def _create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(id="acct_after_stale")

    monkeypatch.setattr(stripe.Account, "create", _create)
    monkeypatch.setattr(
        stripe.AccountLink,
        "create",
        lambda **_kwargs: SimpleNamespace(url="https://connect.test/link"),
    )
    with _backend(db_kind):
        db._execute("DELETE FROM marketplace_developers WHERE developer_id = ?", (dev,))
        db._execute(
            "INSERT INTO marketplace_developers "
            "(developer_id, stripe_account_id, onboarding_complete, stripe_claim_token, stripe_claim_at) "
            "VALUES (?, '', 0, 'old-token', 0)",
            (dev,),
        )
        token = _admin_token()
        result = asyncio.run(developer_onboard_api(_admin_request(token), developer_id=dev))
        assert result["status"] == "success"
        assert len(calls) == 1
        assert _stored_account(db, dev) == "acct_after_stale"


def test_payout_net_equals_sum_of_stripe_transfers() -> None:
    """Fee is floored per purchase, then summed. 5 x 119 cents -> net 540."""
    import random

    from backend.marketplace.fees import split_fee_cents
    from backend.marketplace.payouts import payout_engine

    import backend.database as db

    author = "dev_fee_rows"
    skill = "skill_fee_rows"
    _skill(db, skill, author, price=1.19)
    db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill,))
    cents = [119, 119, 119, 119, 119]
    for amount in cents:
        _ledger(db, "buyer_fee_rows", skill, amount / 100, "purchase")

    async def _earn():
        return await payout_engine.get_developer_earnings(author)

    earnings = asyncio.run(_earn())
    expected = sum(split_fee_cents(c)[1] for c in cents)
    assert expected == 540
    assert int(round(earnings["total_earnings_usd"] * 100)) == expected

    skill_r = "skill_fee_random"
    _skill(db, skill_r, author, price=1.0)
    db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill_r,))
    rng = random.Random(72)
    random_cents = [rng.randint(1, 5000) for _ in range(8)]
    for amount in random_cents:
        _ledger(db, "buyer_fee_rows", skill_r, amount / 100, "purchase")
    earnings_r = asyncio.run(_earn())
    by_skill = {row["skill_id"]: row for row in earnings_r["skills_breakdown"]}
    expected_r = sum(split_fee_cents(c)[1] for c in random_cents)
    assert int(round(by_skill[skill_r]["net_earnings"] * 100)) == expected_r
