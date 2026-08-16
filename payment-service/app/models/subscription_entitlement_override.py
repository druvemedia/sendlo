"""Usage & Limits Tracking, Phase 3 / Admin Control Plane project:
user-keyed entitlement overrides — the mechanism behind both "one shared
Enterprise `Plan` row + per-customer negotiated caps" AND an admin granting
a specific user a feature independent of their plan (including a free-tier
user with no `Subscription` row at all). Holds only the *deltas* from the
resolved plan's own `limits`/`features` — a key absent here falls back to
the plan's value untouched (`app/services/effective_limits.py`'s
`compute_effective_limits`/`compute_effective_features` do the merge;
override wins per-key). Deleting this row (not zeroing its JSON columns) is
what "remove the override" means — the plan's/free-tier's own defaults
apply again with nothing left behind.

Originally subscription-keyed (one row per `Subscription`, unique FK);
generalized to user-keyed (Admin Control Plane project) because an override
is a statement about *the user*, not about a particular subscription or
plan — see `docs/ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md` §8a for the
full precedence/lifecycle rationale (an override now deliberately survives
a plan change, cancellation, or fall-back to Free, and is removed only by
an admin's explicit action). `subscription_id` is kept, now nullable, as
denormalized audit context only (which subscription was active, if any,
when the override was last written) — `user_id` is the join key and the
uniqueness constraint.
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

    # Cross-service reference only, same convention as `Subscription.user_id`
    # itself (no FK — users live in auth-service's own schema; trusted
    # because it comes from a verified JWT `sub` claim / a caller-supplied
    # id already validated to exist by `auth-service` before this write is
    # ever reached). This, not `subscription_id`, is the uniqueness key.
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, unique=True, index=True)
    # Denormalized audit context only, post-generalization — which
    # subscription (if any) was active when this override was last
    # set/replaced. Nullable: a free-tier user with no subscription at all
    # can still receive an override. No longer the join key or unique.
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.subscriptions.id", name="fk_entitlement_overrides_subscription_id"),
        nullable=True,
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
