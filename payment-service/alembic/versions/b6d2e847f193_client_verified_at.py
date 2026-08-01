"""client_verified_at on payments and subscriptions

Revision ID: b6d2e847f193
Revises: a3f7c1d92e64
Create Date: 2026-08-01 00:00:00.000000

Payment Service 2.0, Phase 1 (M1.2). Purely additive. Set by
`POST /checkout/verify` once Razorpay Checkout.js's client-side signature is
confirmed valid — never by anything else, and never mutates `status`. Lets
`GET /checkout/session/{id}` (M1.3) report a genuine `VERIFYING` state
distinct from `CREATED`/`PENDING` instead of the frontend polling blind.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "b6d2e847f193"
down_revision: Union[str, None] = "a3f7c1d92e64"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "payments",
        sa.Column("client_verified_at", sa.DateTime(timezone=True), nullable=True),
        schema="payment",
    )
    op.add_column(
        "subscriptions",
        sa.Column("client_verified_at", sa.DateTime(timezone=True), nullable=True),
        schema="payment",
    )


def downgrade() -> None:
    op.drop_column("subscriptions", "client_verified_at", schema="payment")
    op.drop_column("payments", "client_verified_at", schema="payment")
