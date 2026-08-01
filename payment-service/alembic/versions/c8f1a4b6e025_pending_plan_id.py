"""subscriptions.pending_plan_id

Revision ID: c8f1a4b6e025
Revises: b6d2e847f193
Create Date: 2026-08-01 00:00:00.000000

Payment Service 2.0, Phase 5 (M5.1). Purely additive. A scheduled plan
change (upgrade or downgrade, effective at the next billing cycle) —
deliberately independent of `cancel_at_period_end`, so a scheduled plan
change and a scheduled real cancellation stay two separate concepts, each
with its own sweep.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "c8f1a4b6e025"
down_revision: Union[str, None] = "b6d2e847f193"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "subscriptions",
        sa.Column("pending_plan_id", sa.UUID(), nullable=True),
        schema="payment",
    )
    op.create_foreign_key(
        "fk_subscriptions_pending_plan_id",
        "subscriptions", "plans",
        ["pending_plan_id"], ["id"],
        source_schema="payment", referent_schema="payment",
    )


def downgrade() -> None:
    op.drop_constraint("fk_subscriptions_pending_plan_id", "subscriptions", schema="payment", type_="foreignkey")
    op.drop_column("subscriptions", "pending_plan_id", schema="payment")
