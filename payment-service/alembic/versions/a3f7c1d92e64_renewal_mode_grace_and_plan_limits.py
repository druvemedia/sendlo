"""renewal_mode, grace_until, plan limits/features

Revision ID: a3f7c1d92e64
Revises: 9f2ba4512beb
Create Date: 2026-08-01 00:00:00.000000

Payment Service 2.0, Phase 0 (M0.1 + M0.2). Purely additive:
- `subscriptions.renewal_mode` (AUTO|MANUAL, default AUTO) — lets a
  recurring-priced plan be paid via a real Razorpay Subscription (AUTO) or a
  manually-renewed one-time order (MANUAL), added ahead of the Phase 2 work
  that uses it.
- `subscriptions.grace_until` — added here (a full phase before Phase 4's
  grace-period logic sets/reads it) so `GET /billing/status` (Phase 3) can
  expose a stable field from the start rather than growing one mid-plan.
  Always NULL until Phase 4.
- `plans.limits` / `plans.features` (JSONB, default `{}`) — per-plan caps
  and feature flags, read by the Phase 3 `GET /plans/current` endpoint.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "a3f7c1d92e64"
down_revision: Union[str, None] = "9f2ba4512beb"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    renewal_mode_enum = sa.Enum("AUTO", "MANUAL", name="renewal_mode_enum", schema="payment")
    renewal_mode_enum.create(op.get_bind(), checkfirst=True)

    op.add_column(
        "subscriptions",
        sa.Column("renewal_mode", renewal_mode_enum, server_default="AUTO", nullable=False),
        schema="payment",
    )
    op.add_column(
        "subscriptions",
        sa.Column("grace_until", sa.DateTime(timezone=True), nullable=True),
        schema="payment",
    )

    op.add_column(
        "plans",
        sa.Column("limits", sa.dialects.postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
        schema="payment",
    )
    op.add_column(
        "plans",
        sa.Column("features", sa.dialects.postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
        schema="payment",
    )


def downgrade() -> None:
    op.drop_column("plans", "features", schema="payment")
    op.drop_column("plans", "limits", schema="payment")
    op.drop_column("subscriptions", "grace_until", schema="payment")
    op.drop_column("subscriptions", "renewal_mode", schema="payment")

    sa.Enum(name="renewal_mode_enum", schema="payment").drop(op.get_bind(), checkfirst=True)
