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

Payment Service 2.0.1 ("Plan Configurability"): `slug` is permanent and
never renamed here even when the marketing name changes — `display.
display_name` is what actually changes (e.g. a future "Gold" -> "Creator
Pro" rename edits `display_name` only, `slug` stays `pro-monthly`). Free is
deliberately NOT seeded as a row here — it's represented as "no
non-terminal Subscription exists" (see `app/core/config.py`'s
`DEFAULT_FREE_TIER_*`). Enterprise is also NOT seeded as a row — `Plan.
amount`/`currency`/`billing_interval` are non-nullable, so a generic
"Enterprise" row would be a real, checkoutable Razorpay charge at whatever
placeholder price got seeded; `PlanService`'s catalog composition
synthesizes a non-purchasable Enterprise entry instead (`customizable:
True`, `display.cta: "CONTACT_SALES"`). A real enterprise deal gets its
own one-off hand-seeded row with a real negotiated price when that's
actually needed.
"""

import asyncio

from app.db.session import database
from app.models.enums import BillingInterval
from app.models.plan import Plan
from app.repositories.plan_repository import PlanRepository
from sendlo_shared.logging import configure_logging, get_logger

logger = get_logger("payment-service.seed_plans")

# Amounts are in paise (smallest currency unit) — ₹1 = 100.
#
# `limits`/`features` vocabulary (Payment Service 2.0.1): `limits` values
# are numeric caps, `-1` meaning unlimited. `features` is grouped by
# domain (instagram/workflow/branding/support) — only capabilities that
# actually exist in the product today, no WhatsApp/AI/Email/Telegram
# placeholders. `monthly_messages`/`monthly_comments`/`monthly_dm`/
# `automation_runs` are enforced (Usage & Limits Tracking, Phases 6-7) by
# instagram-service/automation-service directly against Redis — see
# sendlo_shared.usage.METRIC_REGISTRY for the full, code-defined catalog of
# valid `limits` keys (an unrecognized key is rejected at plan-save time).
_starter_limits = {
    "accounts": 1, "automations": 10, "workflow_steps": 20, "message_templates": 50,
    "active_workflows": 10, "monthly_messages": 10_000, "monthly_comments": 10_000, "monthly_dm": 10_000,
    "automation_runs": 10_000,
}
_starter_features = {
    "instagram": {"enabled": True, "interactive_buttons": True, "public_reply": True, "hide_comment": True},
    # follow_gate: Follow to Get Link's plan entitlement (Follow Gate /
    # Phase 2) - False here on purpose (existing plans default off; an
    # admin explicitly opts a plan in later via PATCH /admin/plans/{id},
    # not via this seed script's own defaults).
    "workflow": {"builder": True, "wait_step": True, "media_specific_automation": True, "follow_gate": False},
    "branding": {
        "watermark": {
            "enabled": True, "type": "text", "text": "Powered by Sendlo", "image": None,
            "position": "footer", "opacity": 30, "size": "small",
        }
    },
    "support": {"priority": False},
}

_gold_limits = {
    "accounts": 3, "automations": 50, "workflow_steps": -1, "message_templates": -1,
    "active_workflows": -1, "monthly_messages": 100_000, "monthly_comments": 100_000, "monthly_dm": 100_000,
    "automation_runs": 100_000,
}
_gold_features = {
    "instagram": {"enabled": True, "interactive_buttons": True, "public_reply": True, "hide_comment": True},
    # follow_gate: False here too, same reasoning as Starter's - nothing is
    # auto-enabled by this change; an admin turns it on per plan explicitly.
    "workflow": {"builder": True, "wait_step": True, "media_specific_automation": True, "follow_gate": False},
    # Watermark defaults off for Gold (an "optional" toggle, in product terms) —
    # still fully admin-editable per-row via this same script, same shape as Starter's.
    "branding": {
        "watermark": {
            "enabled": False, "type": "text", "text": "Powered by Sendlo", "image": None,
            "position": "footer", "opacity": 30, "size": "small",
        }
    },
    "support": {"priority": True},
}

_PLANS = [
    {
        "slug": "test-1rs",
        "name": "Test (₹1)",
        "description": "For live end-to-end payment verification only — not a real product plan.",
        "amount": 100,
        "currency": "INR",
        "billing_interval": BillingInterval.ONE_TIME,
        "trial_days": 0,
        "limits": {"accounts": 1, "automations": 1},
        "features": {"instagram": {"enabled": True, "interactive_buttons": True}},
        "allow_auto_subscription": True,
        "allow_manual_payment": True,
        "customizable": False,
        # show_in_pricing=False: active (so checkout still works for live
        # verification) but hidden from the real customer-facing catalog.
        "display": {"display_name": "Test (₹1)", "show_in_pricing": False, "cta": "BUY_NOW", "button_text": "Pay ₹1"},
    },
    {
        "slug": "starter-monthly",
        "name": "Starter",
        "description": "Perfect for creators just getting started.",
        "amount": 49900,
        "currency": "INR",
        "billing_interval": BillingInterval.MONTHLY,
        "trial_days": 7,
        "limits": _starter_limits,
        "features": _starter_features,
        "allow_auto_subscription": True,
        "allow_manual_payment": True,
        "customizable": False,
        "display": {
            "display_name": "Starter", "is_popular": False, "is_recommended": False, "show_in_pricing": True,
            "sort_order": 10, "category": "individual", "button_text": "Start Free Trial", "cta": "START_TRIAL",
            "pricing": {"primary": "₹499/mo"},
        },
    },
    {
        "slug": "starter-yearly",
        "name": "Starter (Yearly)",
        "description": "Perfect for creators just getting started.",
        "amount": 499900,
        "currency": "INR",
        "billing_interval": BillingInterval.YEARLY,
        "trial_days": 7,
        "limits": _starter_limits,
        "features": _starter_features,
        "allow_auto_subscription": True,
        "allow_manual_payment": True,
        "customizable": False,
        "display": {
            "display_name": "Starter", "is_popular": False, "is_recommended": False, "show_in_pricing": True,
            "sort_order": 11, "category": "individual", "button_text": "Start Free Trial", "cta": "START_TRIAL",
            "pricing": {"primary": "₹4,999/yr", "secondary": "₹499/mo", "savings_badge": "Save 17%"},
        },
    },
    {
        "slug": "pro-monthly",
        "name": "Pro",
        "description": "Best for growing creators.",
        "amount": 199900,
        "currency": "INR",
        "billing_interval": BillingInterval.MONTHLY,
        "trial_days": 7,
        "limits": _gold_limits,
        "features": _gold_features,
        "allow_auto_subscription": True,
        "allow_manual_payment": True,
        "customizable": False,
        "display": {
            # Marketing name is "Gold" — slug stays "pro-monthly" forever (see
            # module docstring); this is exactly what display_name is for.
            "display_name": "Gold", "badge": "Most Popular", "is_popular": True, "is_recommended": True,
            "show_in_pricing": True, "sort_order": 20, "category": "individual",
            "highlight_color": "#0092FE", "button_text": "Upgrade Now", "cta": "START_TRIAL",
            "pricing": {"primary": "₹1,999/mo"},
        },
    },
    {
        "slug": "pro-yearly",
        "name": "Pro (Yearly)",
        "description": "Best for growing creators.",
        "amount": 1999900,
        "currency": "INR",
        "billing_interval": BillingInterval.YEARLY,
        "trial_days": 7,
        "limits": _gold_limits,
        "features": _gold_features,
        "allow_auto_subscription": True,
        "allow_manual_payment": True,
        "customizable": False,
        "display": {
            "display_name": "Gold", "badge": "Most Popular", "is_popular": True, "is_recommended": True,
            "show_in_pricing": True, "sort_order": 21, "category": "individual",
            "highlight_color": "#0092FE", "button_text": "Upgrade Now", "cta": "START_TRIAL",
            "pricing": {"primary": "₹19,999/yr", "secondary": "₹1,999/mo", "savings_badge": "Save 17%"},
        },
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
                existing.allow_auto_subscription = spec["allow_auto_subscription"]
                existing.allow_manual_payment = spec["allow_manual_payment"]
                existing.customizable = spec["customizable"]
                existing.display = spec["display"]
                existing.active = True
                await plan_repo.save(existing)
                logger.info("seed_plans.updated", extra={"slug": spec["slug"]})
    await database.dispose()


if __name__ == "__main__":
    configure_logging("payment-service.seed_plans", "INFO", protect_credentials=True)
    asyncio.run(seed_plans())
