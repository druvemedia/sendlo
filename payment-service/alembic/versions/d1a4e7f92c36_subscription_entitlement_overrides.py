"""subscription entitlement overrides

Revision ID: d1a4e7f92c36
Revises: b42c159c5de9
Create Date: 2026-08-12 00:00:00.000000

Usage & Limits Tracking, Phase 3: `payment.subscription_entitlement_overrides`
- per-subscription deltas from the plan's own `limits`/`features`, merged in
by `app/services/effective_limits.py:compute_effective_limits` (override
wins per-key, everything else falls back to the plan). This is what lets a
single "Enterprise" `Plan` row serve every negotiated deal instead of a
bespoke plan row per customer - see the companion Enterprise-seed migration.

Purely additive: no existing `Plan`/`Subscription` row is touched, and a
subscription with no override row here behaves identically to before this
migration (`compute_effective_limits(plan_limits=..., override=None)`).
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d1a4e7f92c36"
down_revision: Union[str, None] = "b42c159c5de9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "subscription_entitlement_overrides",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("subscription_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "limits_override",
            sa.dialects.postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "features_override",
            sa.dialects.postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("note", sa.String(length=1000), nullable=True),
        sa.Column("created_by_admin_id", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["subscription_id"],
            ["payment.subscriptions.id"],
            name="fk_entitlement_overrides_subscription_id",
        ),
        schema="payment",
    )
    op.create_index(
        "ix_entitlement_overrides_subscription_id",
        "subscription_entitlement_overrides",
        ["subscription_id"],
        unique=True,
        schema="payment",
    )


def downgrade() -> None:
    op.drop_index(
        "ix_entitlement_overrides_subscription_id", table_name="subscription_entitlement_overrides", schema="payment"
    )
    op.drop_table("subscription_entitlement_overrides", schema="payment")
