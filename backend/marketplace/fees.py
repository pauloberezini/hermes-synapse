"""Platform fee in integer basis points. One rounding rule for every money path."""

import logging
import os

logger = logging.getLogger(__name__)

PLATFORM_FEE_BPS = 1000


def platform_fee_bps() -> int:
    """0..10000. Unset uses PLATFORM_FEE_BPS (1000). Anything else is rejected."""
    raw = os.environ.get("PLATFORM_FEE_BPS", "").strip()
    if not raw:
        return PLATFORM_FEE_BPS
    try:
        value = int(raw)
    except ValueError:
        raise ValueError("PLATFORM_FEE_BPS") from None
    if value < 0 or value > 10000:
        raise ValueError("PLATFORM_FEE_BPS")
    return value


def validate_platform_fee_at_startup() -> int:
    """Fail fast when PLATFORM_FEE_BPS is not an integer from 0 to 10000."""
    try:
        return platform_fee_bps()
    except ValueError:
        logger.error("PLATFORM_FEE_BPS must be an integer from 0 to 10000")
        raise


def usd_to_cents(amount: float) -> int:
    return int(round(float(amount) * 100))


def cents_to_usd(cents: int) -> float:
    return round(int(cents) / 100, 2)


def split_fee_cents(gross_cents: int, bps: int | None = None) -> tuple[int, int]:
    """Return (fee_cents, developer_net_cents). Fee truncates toward zero."""
    gross = int(gross_cents)
    if gross < 0:
        raise ValueError("gross_cents")
    rate = platform_fee_bps() if bps is None else int(bps)
    fee = gross * rate // 10000
    return fee, gross - fee
