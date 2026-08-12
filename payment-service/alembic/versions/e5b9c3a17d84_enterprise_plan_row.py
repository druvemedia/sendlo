"""enterprise plan row

Revision ID: e5b9c3a17d84
Revises: d1a4e7f92c36
Create Date: 2026-08-12 00:00:01.000000

Usage & Limits Tracking, Phase 3: seeds ONE real, fixed-id `Plan` row for
Enterprise (`slug="enterprise"`) - resolving the audit's finding that
Enterprise was previously pure catalog-display synthesis
(`PlanService.list_catalog`) with no row a real `Subscription` could ever
FK against. A negotiated deal is now: assign the customer's subscription to
THIS row (see `SubscriptionService.admin_assign_plan`, admin-initiated, no
Razorpay), then set only the specific caps that deal actually wants via a
`subscription_entitlement_overrides` row - never a bespoke Plan row per
business.

Deliberately blocked from ordinary self-serve checkout
(`allow_auto_subscription=False`, `allow_manual_payment=False`) - the only
way onto this plan is the admin-assign path. `amount=0`/`currency="INR"`
are placeholders that are never actually charged (checkout is disabled),
kept non-null only because the column itself is NOT NULL. Baseline
`limits` are all `-1` (unlimited) since a real deal is expected to be
generous by default and dial specific caps down via an override, not the
other way around; `features={}` (no plan-level feature flags forced on -
same reasoning, set via overrides per deal).

`PlanService.list_catalog`'s synthesized "Contact Sales" catalog entry is
untouched by this migration - that's a separate, pre-sale marketing
concern (no `Subscription` exists yet at that point) from this real,
post-sale row.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e5b9c3a17d84"
down_revision: Union[str, None] = "d1a4e7f92c36"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Fixed across every environment (dev/staging/prod) so admin-service and
# any future tooling can reference "the Enterprise plan" by a known
# constant rather than looking it up by slug at runtime (see the Phase 3
# review requirement: runtime logic keys off `plan_id`, never a name/slug
# string comparison - this constant exists purely for seed determinism,
# not as something application code branches on).
ENTERPRISE_PLAN_ID = "41e3f196-6627-447e-8ab5-a82ed8aae150"

_UNLIMITED_LIMITS = {
    "accounts": -1,
    "automations": -1,
    "workflow_steps": -1,
    "message_templates": -1,
    "active_workflows": -1,
    "monthly_messages": -1,
    "monthly_dm": -1,
    "monthly_comments": -1,
    "automation_runs": -1,
}


def upgrade() -> None:
    import json

    connection = op.get_bind()
    connection.execute(
        sa.text(
            """
            INSERT INTO payment.plans (
                id, slug, name, description, amount, currency, billing_interval,
                trial_days, active, allow_auto_subscription, allow_manual_payment,
                customizable, limits, features, display
            ) VALUES (
                :id, :slug, :name, :description, :amount, :currency,
                CAST(:billing_interval AS payment.billing_interval_enum),
                :trial_days, :active, :allow_auto_subscription, :allow_manual_payment,
                :customizable, CAST(:limits AS jsonb), CAST(:features AS jsonb), CAST(:display AS jsonb)
            )
            """
        ),
        {
            "id": ENTERPRISE_PLAN_ID,
            "slug": "enterprise",
            "name": "Enterprise",
            "description": "Negotiated per-customer plan, assigned by a Super Admin.",
            "amount": 0,
            "currency": "INR",
            "billing_interval": "YEARLY",
            "trial_days": 0,
            "active": True,
            "allow_auto_subscription": False,
            "allow_manual_payment": False,
            "customizable": True,
            "limits": json.dumps(_UNLIMITED_LIMITS),
            "features": json.dumps({}),
            "display": json.dumps({"cta": "CONTACT_SALES", "show_in_pricing": False}),
        },
    )


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(sa.text("DELETE FROM payment.plans WHERE id = :id"), {"id": ENTERPRISE_PLAN_ID})
