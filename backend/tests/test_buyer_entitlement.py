"""Buyer entitlement follows the checkout subject, including legacy default_user rows."""

from __future__ import annotations

from types import SimpleNamespace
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


def test_legacy_default_user_purchase_stays_with_that_subject(monkeypatch: pytest.MonkeyPatch) -> None:
    import backend.database as db
    from backend.auth import create_session, ensure_user
    from backend.main import app

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_local_not_a_real_key")
    skill = "skill_legacy_default"
    _paid_skill(db, skill, "probe_legacy_tool")
    _purchase(db, "default_user", skill)

    with TestClient(app) as client:
        ensure_user("default_user", role="admin")
        ensure_user("local-admin", role="admin")
        legacy = client.post(
            f"/api/marketplace/skills/{skill}/verify",
            headers={"Authorization": f"Bearer {create_session(subject='default_user')}"},
            json={},
        )
        other = client.post(
            f"/api/marketplace/skills/{skill}/verify",
            headers={"Authorization": f"Bearer {create_session(subject='local-admin')}"},
            json={},
        )
    rows = db._execute(
        "SELECT user_id FROM marketplace_ledger WHERE skill_id = ? AND transaction_type = 'purchase'",
        (skill,),
    )
    assert legacy.status_code == 200
    assert legacy.json()["entitled"] is True
    assert other.json()["entitled"] is False
    assert [r[0] for r in rows] == ["default_user"]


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


def test_platform_fee_startup_rejects_bad_value(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from backend.marketplace.fees import validate_platform_fee_at_startup

    monkeypatch.setenv("PLATFORM_FEE_BPS", "10001")
    with caplog.at_level("ERROR"):
        with pytest.raises(ValueError):
            validate_platform_fee_at_startup()
    assert "PLATFORM_FEE_BPS" in caplog.text
    assert "10001" not in caplog.text
