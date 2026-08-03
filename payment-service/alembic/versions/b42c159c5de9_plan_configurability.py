"""plan configurability (renewal-mode gates, display metadata)

Revision ID: b42c159c5de9
Revises: c8f1a4b6e025
Create Date: 2026-08-01 00:00:00.000000

Payment Service 2.0.1 (approved exception to the post-2.0 backend freeze —
"finish the billing model" rather than expand the platform). Purely
additive, no admin API, no usage tracking — see the plan file's
"Payment Service 2.0.1 — Plan Configurability" section for the full design
discussion:
- `plans.allow_auto_subscription` / `plans.allow_manual_payment` (bool,
  default true) — actually enforced by `CheckoutService.create_checkout`'s
  new `RenewalModeNotAllowed` gate, kept as typed columns (not JSON) since
  they gate a real money flow.
- `plans.customizable` (bool, default false) — Enterprise-only marker,
  purely descriptive; Enterprise itself is never seeded as a real row (see
  `seed_plans.py`), this exists for a future one-off negotiated-price row.
- `plans.display` (JSONB, default `{}`) — pure presentation metadata never
  interpreted server-side (display_name, badge, colors, CTA, pricing
  labels, sort_order, show_in_pricing, ...), same "reserved JSON" pattern
  already used for `limits`/`features`.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "b42c159c5de9"
down_revision: Union[str, None] = "c8f1a4b6e025"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "plans",
        sa.Column("allow_auto_subscription", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        schema="payment",
    )
    op.add_column(
        "plans",
        sa.Column("allow_manual_payment", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        schema="payment",
    )
    op.add_column(
        "plans",
        sa.Column("customizable", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        schema="payment",
    )
    op.add_column(
        "plans",
        sa.Column("display", sa.dialects.postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
        schema="payment",
    )


def downgrade() -> None:
    op.drop_column("plans", "display", schema="payment")
    op.drop_column("plans", "customizable", schema="payment")
    op.drop_column("plans", "allow_manual_payment", schema="payment")
    op.drop_column("plans", "allow_auto_subscription", schema="payment")
