"""One-off operational script to seed/update `plans` rows — same
"manually-triggered, re-runnable" convention as auth-service's
`rebuild_capability_cache.py` (Milestone 10). No plan-authoring API exists
(see the milestone's 10 API routes); this is how plan rows get into the
database at all, in any environment.

Idempotent: re-running updates an existing row (matched by `slug`) in
place rather than creating a duplicate, so pricing/description changes can
be deployed by editing `_PLANS` below and re-running this script — never
by hand-editing rows in the database.

    python -m app.scripts.seed_plans
"""

import asyncio

from app.db.session import database
from app.models.enums import BillingInterval
from app.models.plan import Plan
from app.repositories.plan_repository import PlanRepository
from sendlo_shared.logging import configure_logging, get_logger

logger = get_logger("payment-service.seed_plans")

# Amounts are in paise (smallest currency unit) — ₹1 = 100.
# `limits`/`features` (Payment Service 2.0) are read by GET /plans/current so
# the frontend never hardcodes plan capabilities. Not env-driven — this list
# IS the product catalog, edited here and re-run, never hand-edited in the DB.
_PLANS = [
    {
        "slug": "test-1rs",
        "name": "Test (₹1)",
        "description": "For live end-to-end payment verification only — not a real product plan.",
        "amount": 100,
        "currency": "INR",
        "billing_interval": BillingInterval.ONE_TIME,
        "trial_days": 0,
        "limits": {"connected_accounts": 1, "automations": 1},
        "features": {"interactive_buttons": True, "priority_support": False, "workflow_steps": "limited"},
    },
    {
        "slug": "starter-monthly",
        "name": "Starter",
        "description": "Starter plan, billed monthly.",
        "amount": 49900,
        "currency": "INR",
        "billing_interval": BillingInterval.MONTHLY,
        "trial_days": 7,
        "limits": {"connected_accounts": 1, "automations": 10},
        "features": {"interactive_buttons": True, "priority_support": False, "workflow_steps": "limited"},
    },
    {
        "slug": "pro-monthly",
        "name": "Pro",
        "description": "Pro plan, billed monthly.",
        "amount": 199900,
        "currency": "INR",
        "billing_interval": BillingInterval.MONTHLY,
        "trial_days": 7,
        "limits": {"connected_accounts": 3, "automations": 50},
        "features": {"interactive_buttons": True, "priority_support": True, "workflow_steps": "unlimited"},
    },
    {
        "slug": "pro-yearly",
        "name": "Pro (Yearly)",
        "description": "Pro plan, billed yearly.",
        "amount": 1999900,
        "currency": "INR",
        "billing_interval": BillingInterval.YEARLY,
        "trial_days": 7,
        "limits": {"connected_accounts": 3, "automations": 50},
        "features": {"interactive_buttons": True, "priority_support": True, "workflow_steps": "unlimited"},
    },
]


async def seed_plans() -> None:
    async with database.session_scope() as session:
        plan_repo = PlanRepository(session)
        for spec in _PLANS:
            existing = await plan_repo.get_by_slug(spec["slug"])
            if existing is None:
                await plan_repo.create(Plan(active=True, **spec))
                logger.info("seed_plans.created", extra={"slug": spec["slug"]})
            else:
                existing.name = spec["name"]
                existing.description = spec["description"]
                existing.amount = spec["amount"]
                existing.currency = spec["currency"]
                existing.billing_interval = spec["billing_interval"]
                existing.trial_days = spec["trial_days"]
                existing.limits = spec["limits"]
                existing.features = spec["features"]
                existing.active = True
                await plan_repo.save(existing)
                logger.info("seed_plans.updated", extra={"slug": spec["slug"]})
    await database.dispose()


if __name__ == "__main__":
    configure_logging("payment-service.seed_plans", "INFO")
    asyncio.run(seed_plans())
