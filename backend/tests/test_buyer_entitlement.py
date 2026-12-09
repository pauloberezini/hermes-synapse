"""Buyer entitlement follows the checkout subject, including legacy default_user rows."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient


def _paid_skill(db, skill_id: str, tool_name: str) -> None:
    db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill_id,))
    db._execute("DELETE FROM marketplace_skills WHERE id = ?", (skill_id,))
    db._execute(
        "INSERT INTO marketplace_skills "
        "(id, name, display_name, author, tools, price_type, price_usd) "
        "VALUES (?, ?, ?, 'author_ent', ?, 'paid', 1.19)",
        (skill_id, skill_id, skill_id, f'["{tool_name}"]'),
    )


def _purchase(db, user_id: str, skill_id: str, cents: int = 119) -> None:
    db._execute(
        "INSERT INTO marketplace_ledger "
        "(user_id, skill_id, amount_usd, transaction_type, provider, reference_id) "
        "VALUES (?, ?, ?, 'purchase', 'stripe', ?)",
        (user_id, skill_id, cents / 100, f"cs_{user_id}_{skill_id}"),
    )


def test_buyer_entitlement_matches_checkout_subject(monkeypatch: pytest.MonkeyPatch) -> None:
    import backend.database as db
    from backend.auth import create_session, ensure_user
    from backend.main import app

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_local_not_a_real_key")
    skill = "skill_buyer_ent"
    _paid_skill(db, skill, "probe_buyer_tool")
    _purchase(db, "buyer_a", skill)
    _purchase(db, "buyer_a", "skill_buyer_spend", 250)
    db._execute(
        "INSERT INTO marketplace_skills (id, name, display_name, author, price_type, price_usd) "
        "VALUES ('skill_buyer_spend', 'skill_buyer_spend', 'spend', 'author_ent', 'paid', 2.50)"
    )

    with TestClient(app) as client:
        ensure_user("buyer_a", role="admin")
        ensure_user("buyer_b", role="admin")
        token_a = create_session(subject="buyer_a")
        token_b = create_session(subject="buyer_b")
        owned = client.post(
            f"/api/marketplace/skills/{skill}/verify",
            headers={"Authorization": f"Bearer {token_a}"},
            json={},
        )
        other = client.post(
            f"/api/marketplace/skills/{skill}/verify",
            headers={"Authorization": f"Bearer {token_b}"},
            json={},
        )
        usage = client.get(
            "/api/marketplace/billing/usage",
            headers={"Authorization": f"Bearer {token_a}"},
        )
    assert owned.status_code == 200
    assert owned.json()["entitled"] is True
    assert other.status_code == 200
    assert other.json()["entitled"] is False
    assert usage.status_code == 200
    assert usage.json()["data"]["user_id"] == "buyer_a"
    assert usage.json()["data"]["total_spent_usd"] == 3.69


def test_legacy_default_user_purchase_entitles_single_user_otp_operator(monkeypatch: pytest.MonkeyPatch) -> None:
    import backend.database as db
    from backend.auth import create_session, ensure_user
    from backend.main import app

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_local_not_a_real_key")
    skill = "skill_legacy_default"
    _paid_skill(db, skill, "probe_legacy_tool")
    _purchase(db, "default_user", skill, 119)
    from backend.marketplace.billing_adapter import StripeBillingAdapter

    assert asyncio.run(StripeBillingAdapter().check_entitlement("local-admin", skill)) is True
    assert asyncio.run(StripeBillingAdapter().check_entitlement("buyer_z", skill)) is False

    with TestClient(app) as client:
        ensure_user("default_user", role="admin")
        ensure_user("local-admin", role="admin")
        ensure_user("buyer_z", role="admin")
        otp = client.post(
            f"/api/marketplace/skills/{skill}/verify",
            headers={"Authorization": f"Bearer {create_session(subject='local-admin')}"},
            json={},
        )
        other = client.post(
            f"/api/marketplace/skills/{skill}/verify",
            headers={"Authorization": f"Bearer {create_session(subject='buyer_z')}"},
            json={},
        )
        usage = client.get(
            "/api/marketplace/billing/usage",
            headers={"Authorization": f"Bearer {create_session(subject='local-admin')}"},
        )
        other_usage = client.get(
            "/api/marketplace/billing/usage",
            headers={"Authorization": f"Bearer {create_session(subject='buyer_z')}"},
        )
    rows = db._execute(
        "SELECT user_id FROM marketplace_ledger WHERE skill_id = ? AND transaction_type = 'purchase'",
        (skill,),
    )
    assert otp.status_code == 200
    assert otp.json()["entitled"] is True
    assert other.json()["entitled"] is False
    assert usage.json()["data"]["total_spent_usd"] == 1.19
    assert other_usage.json()["data"]["total_spent_usd"] == 0.0
    assert [r[0] for r in rows] == ["local-admin"]


@pytest.mark.asyncio
async def test_agent_paid_skill_allowed_for_buyer(monkeypatch: pytest.MonkeyPatch) -> None:
    import backend.database as db
    from backend.agent import JarvisAgent

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_local_not_a_real_key")
    monkeypatch.setenv("COMPLEXITY_ROUTING", "always_direct")
    skill = "skill_agent_buyer"
    tool = "probe_paid_tool"
    _paid_skill(db, skill, tool)
    _purchase(db, "buyer_agent", skill)

    calls: list[str] = []

    async def _run(agent: JarvisAgent, buyer: str) -> str:
        tool_body = {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": tool, "arguments": "{}"},
                    }],
                }
            }]
        }
        done_body = {
            "choices": [{
                "message": {"role": "assistant", "content": "finished"}
            }]
        }
        first = MagicMock(status_code=200)
        first.json.return_value = tool_body
        first.text = ""
        second = MagicMock(status_code=200)
        second.json.return_value = done_body
        second.text = ""

        async def _tool(_name, _args, chat_id=None):
            calls.append(buyer)
            return "ok"

        with patch("backend.agent.classify_complexity", new=AsyncMock(return_value="direct")), \
             patch("backend.rag.search_memory", return_value=[]), \
             patch("httpx.AsyncClient.post", new=AsyncMock(side_effect=[first, second])), \
             patch("backend.agent._dispatch_execute_tool_async", new=_tool):
            return await agent.respond("use the paid tool", session_id=f"sess_{buyer}", buyer_subject=buyer)

    agent = JarvisAgent()
    agent.api_key = "test_key"
    agent.api_base = "https://openrouter.ai/api/v1"
    allowed = await _run(agent, "buyer_agent")
    denied = await _run(agent, "buyer_other")
    assert allowed == "finished"
    assert denied == "finished"
    assert calls == ["buyer_agent"]


@pytest.mark.asyncio
async def test_unbound_respond_sees_local_admin_purchase(monkeypatch: pytest.MonkeyPatch) -> None:
    """Telegram/scheduler respond() has no subject and still reads a UI purchase."""
    import backend.database as db
    from backend.agent import JarvisAgent

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_local_not_a_real_key")
    skill = "skill_unbound_owner"
    tool = "probe_unbound_tool"
    _paid_skill(db, skill, tool)
    _purchase(db, "local-admin", skill)
    calls: list[str] = []

    async def _run(agent: JarvisAgent, buyer: str | None) -> None:
        tool_body = {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": tool, "arguments": "{}"},
                    }],
                }
            }]
        }
        done_body = {"choices": [{"message": {"role": "assistant", "content": "finished"}}]}
        first = MagicMock(status_code=200)
        first.json.return_value = tool_body
        first.text = ""
        second = MagicMock(status_code=200)
        second.json.return_value = done_body
        second.text = ""

        async def _tool(_name, _args, chat_id=None):
            calls.append(buyer or "unbound")
            return "ok"

        kwargs = {}
        if buyer is not None:
            kwargs["buyer_subject"] = buyer
        with patch("backend.agent.classify_complexity", new=AsyncMock(return_value="direct")), \
             patch("backend.rag.search_memory", return_value=[]), \
             patch("httpx.AsyncClient.post", new=AsyncMock(side_effect=[first, second])), \
             patch("backend.agent._dispatch_execute_tool_async", new=_tool):
            await agent.respond("use the paid tool", session_id=f"sess_{buyer or 'unbound'}", **kwargs)

    agent = JarvisAgent()
    agent.api_key = "test_key"
    agent.api_base = "https://openrouter.ai/api/v1"
    await _run(agent, None)
    await _run(agent, "buyer_other")
    assert calls == ["unbound"]


def _cents(usd: float) -> int:
    return int(round(float(usd) * 100))


@pytest.mark.parametrize("db_kind", ("sqlite", "postgres_psycopg2", "postgres_psycopg3"))
def test_single_operator_migrates_default_user_ledger(db_kind: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from backend.marketplace.fees import split_fee_cents
    from backend.marketplace.payouts import payout_engine
    from backend.tests.test_atomic_state_transitions import _backend

    monkeypatch.delenv("HERMES_OWNER_EMAIL", raising=False)
    monkeypatch.delenv("HERMES_SOLO_MODE", raising=False)
    author = f"dev_mig_{db_kind}"
    moved_skill = f"skill_mig_move_{db_kind}"
    dup_skill = f"skill_mig_dup_{db_kind}"

    with _backend(db_kind):
        import backend.database as db

        for skill, price in ((moved_skill, 5.0), (dup_skill, 10.0)):
            db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill,))
            db._execute("DELETE FROM marketplace_skills WHERE id = ?", (skill,))
            db._execute(
                "INSERT INTO marketplace_skills (id, name, display_name, author, price_type, price_usd) "
                "VALUES (?, ?, ?, ?, 'paid', ?)",
                (skill, skill, skill, author, price),
            )
        db._execute(
            "INSERT INTO marketplace_ledger (user_id, skill_id, amount_usd, transaction_type, provider, reference_id) "
            "VALUES (?, ?, ?, 'purchase', 'stripe', ?)",
            ("default_user", moved_skill, 5.0, f"cs_move_{db_kind}"),
        )
        db._execute(
            "INSERT INTO marketplace_ledger (user_id, skill_id, amount_usd, transaction_type, provider, reference_id) "
            "VALUES (?, ?, ?, 'purchase', 'stripe', ?)",
            ("local-admin", dup_skill, 10.0, f"cs_dup_{db_kind}"),
        )
        db._execute(
            "INSERT INTO marketplace_ledger (user_id, skill_id, amount_usd, transaction_type, provider, reference_id) "
            "VALUES (?, ?, ?, 'purchase', 'ledger', ?)",
            ("default_user", dup_skill, 10.0, f"cs_dup_{db_kind}"),
        )
        async def _earn():
            return await payout_engine.get_developer_earnings(author)

        before = asyncio.run(_earn())
        before_by = {row["skill_id"]: _cents(row["gross_revenue"]) for row in before["skills_breakdown"]}
        with caplog.at_level("INFO"):
            moved = db.migrate_owner_ledger()
            again = db.migrate_owner_ledger()
        after = asyncio.run(_earn())
        after_by = {row["skill_id"]: _cents(row["net_earnings"]) for row in after["skills_breakdown"]}
        dup_rows = db._execute(
            "SELECT user_id, amount_usd FROM marketplace_ledger WHERE skill_id = ? AND reference_id = ?",
            (dup_skill, f"cs_dup_{db_kind}"),
        )
        moved_rows = db._execute(
            "SELECT user_id FROM marketplace_ledger WHERE skill_id = ?",
            (moved_skill,),
        )

    assert moved == 1
    assert again == 0
    assert before_by[moved_skill] == 500
    assert _cents(next(r["gross_revenue"] for r in before["skills_breakdown"] if r["skill_id"] == moved_skill)) == 500
    assert [r[0] for r in moved_rows] == ["local-admin"]
    assert len(dup_rows) == 1
    assert (dup_rows[0]["user_id"] if isinstance(dup_rows[0], dict) else dup_rows[0][0]) == "local-admin"
    assert after_by[moved_skill] == split_fee_cents(500)[1]
    assert after_by[dup_skill] == split_fee_cents(1000)[1]
    assert "cs_dup_" not in caplog.text
    assert "moved=1" in caplog.text


def test_multi_user_mode_does_not_move_default_user_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    import backend.database as db

    monkeypatch.setenv("HERMES_SOLO_MODE", "0")
    skill = "skill_mig_multi"
    db._execute("DELETE FROM marketplace_ledger WHERE skill_id = ?", (skill,))
    db._execute(
        "INSERT INTO marketplace_ledger (user_id, skill_id, amount_usd, transaction_type, provider, reference_id) "
        "VALUES ('default_user', ?, 4.0, 'purchase', 'stripe', 'cs_multi')",
        (skill,),
    )
    assert db.migrate_owner_ledger() == 0
    rows = db._execute(
        "SELECT user_id FROM marketplace_ledger WHERE skill_id = ?",
        (skill,),
    )
    assert [r[0] for r in rows] == ["default_user"]


def test_platform_fee_startup_rejects_bad_value(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from backend.marketplace.fees import validate_platform_fee_at_startup

    monkeypatch.setenv("PLATFORM_FEE_BPS", "10001")
    with caplog.at_level("ERROR"):
        with pytest.raises(ValueError):
            validate_platform_fee_at_startup()
    assert "PLATFORM_FEE_BPS" in caplog.text
    assert "10001" not in caplog.text
