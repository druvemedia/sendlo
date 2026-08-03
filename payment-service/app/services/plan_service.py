"""Read-only access to `plans`. No create/update surface — none of the
milestone's 10 API routes author plans; rows are seeded via
`app/scripts/seed_plans.py` (see plan deviation #11).

Payment Service 2.0.1 ("Plan Configurability") added `list_catalog`: the
single composed response `GET /plans` returns, combining real seeded rows
with two synthesized, non-purchasable entries — Free (no `Plan` row exists
for it, see `app/core/config.py`) and Enterprise (deliberately never
seeded as a real row, since `Plan.amount`/`currency`/`billing_interval`
are non-nullable and a placeholder price would be a real, checkoutable
Razorpay charge — see the plan file's "Payment Service 2.0.1" section,
decision #2).
"""

import uuid

from app.core.config import Settings
from app.models.plan import Plan
from app.repositories.plan_repository import PlanRepository
from app.schemas.plan import CatalogPlanEntry, FeatureCatalogEntry, PlanListResponse
from app.services.exceptions import PlanNotFound

_FREE_PLAN_SLUG = "free"
_FREE_PLAN_NAME = "Free"
_ENTERPRISE_PLAN_SLUG = "enterprise"
_ENTERPRISE_PLAN_NAME = "Enterprise"

# The feature catalog: a small, hardcoded {key, label, icon} list so the
# frontend never hardcodes feature display copy or maintains a second
# lookup table for icons. `key` is a flat, globally-unique snake_case
# identifier — each plan's actual value for a given key lives inside that
# plan's own grouped `features` object (see `Plan.features`'s docstring for
# the group shape); this catalog is metadata about the feature itself
# (what to call it, what icon to show), not a per-plan value.
_FEATURE_CATALOG: list[tuple[str, str, str | None]] = [
    ("public_reply", "Public Reply", "message-circle"),
    ("interactive_buttons", "Interactive Buttons", "mouse-pointer-click"),
    ("hide_comment", "Hide Comment", "eye-off"),
    ("workflow_builder", "Workflow Builder", "workflow"),
    ("wait_step", "Wait Step", "clock"),
    ("media_specific_automation", "Media-Specific Automation", "image"),
    ("watermark", "Sendlo Watermark", "droplet"),
    ("priority_support", "Priority Support", "headset"),
]

# Enterprise's synthesized features mirror Gold's full set (an Enterprise
# deal negotiates everything Gold has, plus more) — only `limits` stays
# `{}` (decision #3: "nothing fixed, fully negotiated", distinct from a
# real plan's `-1` "unlimited" sentinel).
_ENTERPRISE_FEATURES = {
    "instagram": {"enabled": True, "interactive_buttons": True, "public_reply": True, "hide_comment": True},
    "workflow": {"builder": True, "wait_step": True, "media_specific_automation": True},
    "branding": {
        "watermark": {"enabled": False, "type": "text", "text": None, "image": None, "position": "footer", "opacity": 0, "size": "small"}
    },
    "support": {"priority": True},
}


class PlanService:
    def __init__(self, *, plan_repo: PlanRepository) -> None:
        self._plans = plan_repo

    async def list_active_plans(self) -> list[Plan]:
        return await self._plans.list_active()

    async def get_plan(self, plan_id: uuid.UUID) -> Plan:
        plan = await self._plans.get_by_id(plan_id)
        if plan is None or not plan.active:
            raise PlanNotFound()
        return plan

    async def list_catalog(self, *, settings: Settings) -> PlanListResponse:
        real_plans = [
            p for p in await self._plans.list_active()
            if p.display.get("show_in_pricing", True) is not False
        ]
        real_plans.sort(key=lambda p: p.display.get("sort_order", 999_999))

        free_entry = CatalogPlanEntry(
            id=None, slug=_FREE_PLAN_SLUG, name=_FREE_PLAN_NAME, description=None,
            amount=None, currency=None, billing_interval=None, trial_days=None,
            limits=settings.free_tier_limits, features=settings.free_tier_features,
            allow_auto_subscription=False, allow_manual_payment=False, customizable=False,
            display={"display_name": _FREE_PLAN_NAME, "sort_order": -1, "cta": "BUY_NOW", "button_text": "Get Started"},
        )
        enterprise_entry = CatalogPlanEntry(
            id=None, slug=_ENTERPRISE_PLAN_SLUG, name=_ENTERPRISE_PLAN_NAME, description=None,
            amount=None, currency=None, billing_interval=None, trial_days=None,
            limits={}, features=_ENTERPRISE_FEATURES,
            allow_auto_subscription=False, allow_manual_payment=False, customizable=True,
            display={
                "display_name": _ENTERPRISE_PLAN_NAME, "sort_order": 999_999, "category": "enterprise",
                "cta": "CONTACT_SALES", "button_text": "Contact Sales",
            },
        )

        plans = [
            free_entry,
            *[CatalogPlanEntry.model_validate(p) for p in real_plans],
            enterprise_entry,
        ]
        features = [FeatureCatalogEntry(key=key, label=label, icon=icon) for key, label, icon in _FEATURE_CATALOG]
        return PlanListResponse(features=features, plans=plans)
