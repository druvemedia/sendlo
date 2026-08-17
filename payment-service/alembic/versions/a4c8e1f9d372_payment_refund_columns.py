"""payment refund columns

Revision ID: a4c8e1f9d372
Revises: f1a9d3c7e264
Create Date: 2026-08-17 00:00:00.000000

Super Admin Control Plane project, Part J2: adds two nullable, additive
columns to `payments` — `refunded_amount` (paise) and `refunded_at`
(timestamptz). `PaymentService.record_refunded` flips `Payment.status` from
CAPTURED to REFUNDED in place on the same row (no separate `Refund` model
exists), which previously discarded both the refunded amount and the
refund's own timestamp the moment the row was saved — recoverable only from
the transient webhook payload / the `PaymentRefundedEvent`, never from the
`payments` table itself. This closes that gap so revenue-summary queries
(Part J3) can report an accurate Refund Amount for a period without
re-deriving it from the event stream.

No backfill: existing REFUNDED rows get `refunded_amount IS NULL`/
`refunded_at IS NULL`, which the summary endpoint (`GET
/internal/payments/summary`) reports as incomplete/unknown for any period
predating this migration's deploy, never as zero — see
`PaymentRepository.sum_refunded_in_range`.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a4c8e1f9d372"
down_revision: Union[str, None] = "f1a9d3c7e264"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("payments", sa.Column("refunded_amount", sa.Integer(), nullable=True), schema="payment")
    op.add_column(
        "payments", sa.Column("refunded_at", sa.DateTime(timezone=True), nullable=True), schema="payment"
    )


def downgrade() -> None:
    op.drop_column("payments", "refunded_at", schema="payment")
    op.drop_column("payments", "refunded_amount", schema="payment")
