"""The `payment.plans` table: purchasable plans. `amount`/`currency` are the
single source of truth for checkout pricing — `CheckoutService` never trusts
a client-supplied amount, it always reads this row. Initial rows are seeded
via `app/scripts/seed_plans.py`; `app/api/v1/internal_plan.py`
(`AdminPlanService`) is the live plan-authoring API used for every edit
after that.
"""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import BillingInterval
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin

# Reserved, immutable identity for the one canonical Free plan row (Super
# Admin Control Plane project — see
# docs/SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md §A8/§6a). Seeded by
# `alembic/versions/f1a9d3c7e264_free_plan_row.py`. `AdminPlanService`
# rejects `create_plan`/`duplicate_plan` targeting this slug and refuses
# `archive_plan`/`delete_plan` on the row that has it — a second plan can
# never claim this identity, and this one can never be removed. Same
# pattern as `e5b9c3a17d84_enterprise_plan_row.py`'s `ENTERPRISE_PLAN_ID`,
# but keyed by slug (looked up, not hardcoded as a UUID) since application
# code needs to *recognize* this row generically, not just seed it once.
FREE_PLAN_SLUG = "free"


class Plan(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "plans"

    slug: Mapped[str] = mapped_column(String(100), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)  # smallest currency unit (paise)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR", server_default="INR")
    billing_interval: Mapped[BillingInterval] = mapped_column(
        Enum(
            BillingInterval,
            name="billing_interval_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    trial_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    # Lazily-created Razorpay Plan id (plan_xxx), cached on first checkout
    # for this plan so a second subscriber doesn't create a duplicate
    # Razorpay-side Plan object. NULL for ONE_TIME plans (Orders API path
    # never touches Razorpay Plans) and for MONTHLY/YEARLY plans that have
    # never been checked out yet. Not in the milestone spec's literal field
    # list — see plan deviation #1.
    provider_plan_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Per-plan caps (e.g. {"accounts": 3, "automations": 50, "workflow_steps": -1})
    # and feature flags, grouped by domain (e.g.
    # {"instagram": {"public_reply": true}, "branding": {"watermark": {...}}}),
    # read by GET /plans (catalog) and GET /plans/current so the frontend
    # never hardcodes plan capabilities. Payment-service owns and exposes
    # this data directly; it does not track how much of a limit a creator
    # has actually used — that's composed by the frontend from
    # automation-service's/instagram-service's own existing list endpoints.
    # `-1` means unlimited for a real priced plan; `{}` (Enterprise only)
    # means "nothing fixed, fully negotiated" rather than a per-key sentinel.
    limits: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    features: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    # Payment Service 2.0.1: actually enforced by CheckoutService's
    # RenewalModeNotAllowed gate (not just descriptive) — kept as typed
    # columns rather than folded into a JSON blob since they gate a real
    # money flow. Both default true so every plan seeded before this
    # migration keeps behaving exactly as it did (both modes allowed).
    allow_auto_subscription: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    allow_manual_payment: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    # Enterprise-only marker. Purely descriptive today — nothing branches
    # on it server-side, since Enterprise is never seeded as a real,
    # checkoutable row in the first place (see seed_plans.py and the plan
    # file's Payment Service 2.0.1 section, decision #2 — a real enterprise
    # deal gets its own one-off hand-seeded row with a real negotiated
    # price, set customizable=True then).
    customizable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    # Pure presentation metadata never interpreted server-side: display_name,
    # badge, is_popular, is_recommended, show_in_pricing, sort_order,
    # category, highlight_color/background_color/border_color, button_text,
    # cta ("BUY_NOW" | "START_TRIAL" | "CONTACT_SALES" | "COMING_SOON"),
    # pricing ({primary, secondary, savings_badge} — pre-formatted display
    # strings only, never parsed back into a number; amount/currency remain
    # the actual charged values). JSON rather than typed columns since,
    # unlike name/description, this is admin-panel-styling metadata
    # expected to keep growing, same as limits/features already do.
    display: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    # Admin Control Plane project: soft "retired" marker, same convention
    # as `auth.users.deleted_at` — NULL means not archived. Distinct from
    # `active` (which already meant "visible/subscribable" and keeps that
    # meaning unchanged): `archived_at IS NOT NULL` additionally means
    # "hidden from the admin's default plan list, can never be assigned to
    # a new subscription regardless of `active`, and can only be reversed
    # by an explicit, audited restore." Purely additive column — every
    # existing query/route is unaffected until new code starts filtering
    # on it.
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (UniqueConstraint("slug", name="uq_plans_slug"),)
