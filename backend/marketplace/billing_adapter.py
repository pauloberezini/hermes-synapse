"""
Marketplace Pluggable Billing Adapter Engine (Phase 5 - Monetization & Billing)

Provides abstract billing interfaces and adapters:
- NoOpBillingAdapter: Open-source free mode (default, 0 vendor lock-in)
"""

import abc
import hashlib
import os
import secrets
import logging
from typing import Any, Dict, Optional
try:
    import stripe
except ImportError:
    stripe = None
from backend.database import (
    _execute,
    db_begin_connect_claim,
    db_finish_connect_claim,
    db_get_developer_stripe_account,
    db_release_connect_claim,
)
from backend.marketplace.fees import split_fee_cents, usd_to_cents

logger = logging.getLogger(__name__)


def _stripe_idempotency_key(prefix: str, *parts: str) -> str:
    material = "\0".join(parts).encode()
    return prefix + hashlib.sha256(material).hexdigest()


def _request_nonce(request_nonce: str | None) -> str:
    nonce = (request_nonce or "").strip()
    return nonce or secrets.token_hex(16)


class BaseBillingAdapter(abc.ABC):
    """Abstract base class for marketplace billing providers."""

    @abc.abstractmethod
    async def check_entitlement(self, user_id: str, skill_id: str) -> bool:
        """Check if user is entitled to execute a paid skill."""
        pass

    @abc.abstractmethod
    async def record_usage_charge(self, user_id: str, skill_id: str, amount_usd: float) -> Dict[str, Any]:
        """Record usage charge transaction in billing ledger."""
        pass

    @abc.abstractmethod
    async def create_checkout_session(
        self,
        user_id: str,
        skill_id: str,
        redirect_url: str,
        request_nonce: str | None = None,
    ) -> Dict[str, Any]:
        """Generate checkout URL or payment request for skill access."""
        pass


class NoOpBillingAdapter(BaseBillingAdapter):
    """Default Open-Source Billing Adapter (100% free mode, zero vendor lock-in)."""

    async def check_entitlement(self, user_id: str, skill_id: str) -> bool:
        return True

    async def record_usage_charge(self, user_id: str, skill_id: str, amount_usd: float) -> Dict[str, Any]:
        _execute("""
            INSERT INTO marketplace_ledger (user_id, skill_id, amount_usd, transaction_type, provider, reference_id)
            VALUES (?, ?, ?, 'free_grant', 'noop', 'free_tier')
        """, (user_id, skill_id, amount_usd))
        return {"status": "success", "provider": "noop", "charged_usd": 0.0}

    async def create_checkout_session(
        self,
        user_id: str,
        skill_id: str,
        redirect_url: str,
        request_nonce: str | None = None,
    ) -> Dict[str, Any]:
        return {
            "status": "success",
            "provider": "noop",
            "checkout_url": redirect_url,
            "message": "Skill is free. No payment required."
        }


class StripeBillingAdapter(BaseBillingAdapter):
    def __init__(self):
        if stripe is None:
            raise ImportError("Stripe is not installed. Run `pip install stripe` to use StripeBillingAdapter.")
        stripe.api_key = os.environ.get("STRIPE_SECRET_KEY")

    async def check_entitlement(self, user_id: str, skill_id: str) -> bool:
        # If it's a free skill, always true
        rows = _execute("SELECT price_type FROM marketplace_skills WHERE id = ?", (skill_id,))
        if rows and rows[0][0] == 'free':
            return True
        from backend.marketplace.subjects import owner_subject_aliases

        aliases = tuple(sorted(owner_subject_aliases(user_id)))
        marks = ",".join(["?"] * len(aliases))
        purchase = _execute(
            f"SELECT id FROM marketplace_ledger WHERE user_id IN ({marks}) AND skill_id = ? AND transaction_type = 'purchase'",
            (*aliases, skill_id),
        )
        return len(purchase) > 0

    async def record_usage_charge(self, user_id: str, skill_id: str, amount_usd: float) -> Dict[str, Any]:
        # Typically use Stripe metered billing, but for simple MVP just record
        _execute("""
            INSERT INTO marketplace_ledger (user_id, skill_id, amount_usd, transaction_type, provider, reference_id)
            VALUES (?, ?, ?, 'usage', 'stripe', 'pending')
        """, (user_id, skill_id, amount_usd))
        return {"status": "success", "provider": "stripe", "charged_usd": amount_usd}

    async def create_checkout_session(
        self,
        user_id: str,
        skill_id: str,
        redirect_url: str,
        request_nonce: str | None = None,
    ) -> Dict[str, Any]:
        # Get skill details
        rows = _execute("SELECT id, display_name, price_usd, author FROM marketplace_skills WHERE id = ?", (skill_id,))
        if not rows:
            raise ValueError("Skill not found")
        skill = {
            'id': rows[0][0],
            'display_name': rows[0][1],
            'price_usd': rows[0][2],
            'author': rows[0][3]
        }
        if skill['price_usd'] <= 0:
            return await NoOpBillingAdapter().create_checkout_session(
                user_id, skill_id, redirect_url, request_nonce
            )

        owner = skill['author']
        stripe_account_id = db_get_developer_stripe_account(owner)
        if not stripe_account_id:
            raise ValueError("Skill author has not configured Stripe payouts")

        unit_amount = usd_to_cents(skill['price_usd'])
        success_url = redirect_url + "?checkout=success&skill_id=" + skill_id
        cancel_url = redirect_url + "?checkout=canceled"
        display_name = str(skill['display_name'] or "")
        description = f"Lifetime access to {display_name} skill on Hermes Marketplace"
        fee_cents, _developer_net = split_fee_cents(unit_amount)
        nonce = _request_nonce(request_nonce)
        # Every value sent on the Session is in the key, so a changed param is a new key.
        idempotency_key = _stripe_idempotency_key(
            "checkout_",
            user_id,
            skill_id,
            nonce,
            str(unit_amount),
            str(fee_cents),
            stripe_account_id,
            success_url,
            cancel_url,
            display_name,
            description,
            "usd",
            "payment",
            "1",
        )

        # Create Stripe Checkout Session
        session = stripe.checkout.Session.create(
            payment_method_types=['card'],
            line_items=[{
                'price_data': {
                    'currency': 'usd',
                    'unit_amount': unit_amount,
                    'product_data': {
                        'name': display_name,
                        'description': description,
                    },
                },
                'quantity': 1,
            }],
            mode='payment',
            success_url=success_url,
            cancel_url=cancel_url,
            payment_intent_data={
                'application_fee_amount': fee_cents,
                'transfer_data': {
                    'destination': stripe_account_id,
                },
            },
            client_reference_id=f"{user_id}::{skill_id}",
            idempotency_key=idempotency_key,
        )
        return {
            "status": "success",
            "provider": "stripe",
            "checkout_url": session.url
        }


def _create_connect_account(developer_id: str) -> str:
    account = stripe.Account.create(
        type="express",
        capabilities={
            "card_payments": {"requested": True},
            "transfers": {"requested": True},
        },
        metadata={"developer_id": developer_id},
        idempotency_key=_stripe_idempotency_key("connect_", developer_id),
    )
    account_id = getattr(account, "id", None)
    if not isinstance(account_id, str) or not account_id.strip():
        raise ValueError("stripe account id missing")
    return account_id


def ensure_developer_connect_account(developer_id: str) -> str:
    """Return the stored Connect account id, creating one Stripe account at most.

    The database claim is committed before the Stripe call. A fresh claim from
    another request raises ConnectClaimInProgress.
    """
    if stripe is None:
        raise ImportError("Stripe is not installed. Run `pip install stripe` to use StripeBillingAdapter.")
    stripe.api_key = os.environ.get("STRIPE_SECRET_KEY")

    kind, value = db_begin_connect_claim(developer_id)
    if kind == "ready":
        return value
    try:
        account_id = _create_connect_account(developer_id)
    except Exception:
        db_release_connect_claim(developer_id, value)
        raise
    return db_finish_connect_claim(developer_id, value, account_id)


def get_billing_adapter() -> BaseBillingAdapter:
    """Factory function returning active BillingAdapter based on environment configuration."""
    if os.environ.get("STRIPE_SECRET_KEY") and stripe is not None:
        return StripeBillingAdapter()
    return NoOpBillingAdapter()
