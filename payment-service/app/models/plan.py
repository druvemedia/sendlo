"""The `payment.plans` table: purchasable plans. `amount`/`currency` are the
single source of truth for checkout pricing — `CheckoutService` never trusts
a client-supplied amount, it always reads this row. No plan-authoring API
exists (see the 10 API routes); rows are seeded via `app/scripts/seed_plans.py`.
"""

from sqlalchemy import Boolean, Enum, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import BillingInterval
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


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

    # Per-plan caps (e.g. {"connected_accounts": 3, "automations": 50}) and
    # feature flags (e.g. {"interactive_buttons": true}), read by
    # GET /plans/current so the frontend never hardcodes plan capabilities.
    # Payment-service owns and exposes this data directly; it does not
    # track how much of a limit a creator has actually used — that's
    # composed by the frontend from automation-service's/instagram-service's
    # own existing list endpoints.
    limits: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    features: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    __table_args__ = (UniqueConstraint("slug", name="uq_plans_slug"),)
