"""free plan row

Revision ID: f1a9d3c7e264
Revises: c9f5a3e7b204
Create Date: 2026-08-17 00:00:00.000000

Super Admin Control Plane project: seeds ONE real, fixed-id `Plan` row for
Free (`slug="free"`) — resolving the finding documented in
docs/SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md §A8/§6a-§6h that Free
was previously represented only as "no non-terminal Subscription exists,"
with its actual limits/features hardcoded independently (and disagreeing)
across four different services' own constants. This migration mirrors
`e5b9c3a17d84_enterprise_plan_row.py`'s approach exactly: one fixed-id row,
seeded once via raw SQL, `allow_auto_subscription=False`/
`allow_manual_payment=False` so it can never be checkout-referenced —
`no active subscription` continues to mean Free exactly as before this
migration; the row is read directly by slug, never joined through
`Subscription`. Zero changes to checkout, Razorpay, or webhooks.

Seed values (D1, approved 2026-08-17: "richer set") are captured VERBATIM
from `app/core/config.py`'s `DEFAULT_FREE_TIER_LIMITS`/
`DEFAULT_FREE_TIER_FEATURES` — payment-service's own copy, the fullest of
the four pre-existing constants — not redesigned here, so the "zero
behavior change for payment-service's own reads on first deploy" property
is provable by diffing this migration's literals against that config
module. The one explicit addition is `workflow.follow_gate: false`, present
implicitly today via `.get("workflow", {}).get("follow_gate", False)`
defaulting to `False` when absent — made explicit here so the key is
visible and editable through the Admin Panel like every other plan's
`workflow.follow_gate`, with no behavior change (absent and
explicitly-`false` are equivalent to every existing reader).

Protection against a second row ever claiming `slug="free"` (reserved-slug
guard in `create_plan`/`duplicate_plan`) and against this row being
archived/deleted (guard in `archive_plan`/`delete_plan`) is enforced in
`AdminPlanService`, not the database — see that module for the actual
checks; this migration only seeds the row.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f1a9d3c7e264"
down_revision: Union[str, None] = "c9f5a3e7b204"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Fixed across every environment (dev/staging/prod), same reasoning as
# ENTERPRISE_PLAN_ID in e5b9c3a17d84_enterprise_plan_row.py — a known
# constant so admin-service and any future tooling can reference "the Free
# plan" without a runtime slug lookup, purely for seed determinism.
FREE_PLAN_ID = "6b3e9a15-2f47-4c8d-9a01-7d5e2c4f8b91"

# Verbatim copy of app/core/config.py's DEFAULT_FREE_TIER_LIMITS.
_FREE_LIMITS = {
    "accounts": 1,
    "automations": 3,
    "workflow_steps": 5,
    "message_templates": 10,
    "active_workflows": 3,
    "monthly_messages": 1000,
    "monthly_comments": 1000,
    "monthly_dm": 1000,
}

# Verbatim copy of app/core/config.py's DEFAULT_FREE_TIER_FEATURES, plus one
# explicit `workflow.follow_gate: false` (see module docstring — no
# behavior change, makes an already-implicit default visible/editable).
_FREE_FEATURES = {
    "instagram": {"enabled": True, "interactive_buttons": True, "public_reply": True, "hide_comment": True},
    "workflow": {
        "builder": True,
        "wait_step": True,
        "media_specific_automation": False,
        "follow_gate": False,
    },
    "branding": {
        "watermark": {
            "enabled": True,
            "type": "text",
            "text": "Powered by Sendlo",
            "image": None,
            "position": "footer",
            "opacity": 30,
            "size": "small",
        }
    },
    "support": {"priority": False},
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
            "id": FREE_PLAN_ID,
            "slug": "free",
            "name": "Free",
            "description": "Default plan for every user with no active subscription. Configuration source only — never checkout-referenced.",
            "amount": 0,
            "currency": "INR",
            "billing_interval": "MONTHLY",
            "trial_days": 0,
            "active": True,
            "allow_auto_subscription": False,
            "allow_manual_payment": False,
            "customizable": False,
            "limits": json.dumps(_FREE_LIMITS),
            "features": json.dumps(_FREE_FEATURES),
            "display": json.dumps({"show_in_pricing": False}),
        },
    )


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(sa.text("DELETE FROM payment.plans WHERE id = :id"), {"id": FREE_PLAN_ID})
