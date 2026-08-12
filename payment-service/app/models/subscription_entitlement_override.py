"""Usage & Limits Tracking, Phase 3: per-subscription entitlement overrides
— the mechanism behind "one shared Enterprise `Plan` row + per-customer
negotiated caps" instead of a bespoke `Plan` row for every business deal.
One row per `Subscription` (unique FK), holding only the *deltas* from the
plan's own `limits`/`features` — a key absent here falls back to the plan's
value untouched (`app/services/effective_limits.py:compute_effective_limits`
does the merge; override wins per-key). Deleting this row (not zeroing its
JSON columns) is what "remove the override" means — the plan's own defaults
apply again with nothing left behind.
"""

import uuid

from sqlalchemy import ForeignKey, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class SubscriptionEntitlementOverride(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "subscription_entitlement_overrides"

    subscription_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.subscriptions.id", name="fk_entitlement_overrides_subscription_id"),
        nullable=False,
        unique=True,
        index=True,
    )
    # Same shape/convention as Plan.limits/Plan.features (-1 = unlimited,
    # 0 = disabled) - only keys actually being overridden appear here.
    limits_override: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    features_override: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    # Free-text reason a Super Admin set this override (e.g. "Negotiated
    # deal, Aug 2026 - 50 accounts, unlimited messages") - never
    # interpreted server-side, purely for admin-panel display/audit context.
    note: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    # The admin who last set this override - audit context only, mirrors
    # `AdminAuditLog`'s own `admin_user_id` convention. Not a FK across
    # service boundaries (admin.admin_users lives in a different service's
    # schema) - stored as a plain string, same as `action_id` correlation
    # elsewhere in this codebase.
    created_by_admin_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
