from typing import Any, Dict
from backend.database import _execute
from backend.marketplace.fees import cents_to_usd, platform_fee_bps, split_fee_cents, usd_to_cents

class PayoutEngine:
    async def get_developer_earnings(self, developer_id: str) -> Dict[str, Any]:
        """
        Calculate total earnings for a developer across all their skills.
        """
        # Find all skills authored by this developer
        skills = _execute(
            "SELECT id FROM marketplace_skills WHERE author = ?", 
            (developer_id,)
        )
        
        if not skills:
            return {"developer_id": developer_id, "total_earnings_usd": 0.0, "skills_breakdown": []}
            
        # Handle dict or tuple row from _execute
        skill_ids = [s["id"] if isinstance(s, dict) else s[0] for s in skills]
        placeholders = ",".join(["?"] * len(skill_ids))
        
        # One row has one transaction_type. Fee is floored per row, then summed.
        ledger_entries = _execute(
            f"SELECT skill_id, amount_usd FROM marketplace_ledger WHERE skill_id IN ({placeholders}) AND transaction_type IN ('payment', 'purchase')",
            (*skill_ids,)
        )

        totals: dict[str, list[int]] = {}
        for entry in ledger_entries:
            skill_id = entry["skill_id"] if isinstance(entry, dict) else entry[0]
            amount = entry["amount_usd"] if isinstance(entry, dict) else entry[1]
            gross_cents = usd_to_cents(float(amount or 0.0))
            _fee_cents, net_cents = split_fee_cents(gross_cents)
            bucket = totals.setdefault(str(skill_id), [0, 0])
            bucket[0] += gross_cents
            bucket[1] += net_cents

        total_earnings = 0
        breakdown = []
        for skill_id, (gross_cents, net_cents) in totals.items():
            total_earnings += net_cents
            breakdown.append({
                "skill_id": skill_id,
                "gross_revenue": cents_to_usd(gross_cents),
                "net_earnings": cents_to_usd(net_cents),
            })

        bps = platform_fee_bps()
        return {
            "developer_id": developer_id,
            "total_earnings_usd": cents_to_usd(total_earnings),
            "platform_fee_bps": bps,
            "platform_fee_percent": bps / 10000,
            "skills_breakdown": breakdown
        }

    async def get_billing_usage(self, user_id: str) -> Dict[str, Any]:
        """
        Calculate total amount spent by a user.
        """
        from backend.marketplace.subjects import owner_subject_aliases

        aliases = tuple(sorted(owner_subject_aliases(user_id)))
        marks = ",".join(["?"] * len(aliases))
        ledger_entries = _execute(
            f"SELECT skill_id, SUM(amount_usd) as total_spent FROM marketplace_ledger WHERE user_id IN ({marks}) AND transaction_type IN ('payment', 'purchase') GROUP BY skill_id",
            aliases,
        )
        
        total_spent = 0.0
        breakdown = []
        for entry in ledger_entries:
            skill_id = entry["skill_id"] if isinstance(entry, dict) else entry[0]
            spent = entry["total_spent"] if isinstance(entry, dict) else entry[1]
            spent = float(spent or 0.0)
            total_spent += spent
            breakdown.append({
                "skill_id": skill_id,
                "total_spent_usd": round(spent, 2)
            })
            
        return {
            "user_id": user_id,
            "total_spent_usd": round(total_spent, 2),
            "skills_breakdown": breakdown
        }

payout_engine = PayoutEngine()
