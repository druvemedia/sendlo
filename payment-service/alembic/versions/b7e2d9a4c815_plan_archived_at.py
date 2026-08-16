"""plan archived_at

Revision ID: b7e2d9a4c815
Revises: a1c4f8e2b6d3
Create Date: 2026-08-16 00:00:01.000000

Admin Control Plane project: adds `plans.archived_at`, the soft-retire
marker for the new admin-service-driven plan archive/restore/delete
lifecycle (see `docs/ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md` §5.1).
`active` keeps its existing meaning (visible/subscribable) untouched;
`archived_at IS NOT NULL` additionally blocks new assignment regardless of
`active` and hides the plan from the admin's default list.

Purely additive: nullable, no default that changes any existing row's
behavior — every plan is unarchived until an admin explicitly archives it.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b7e2d9a4c815"
down_revision: Union[str, None] = "a1c4f8e2b6d3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("plans", sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True), schema="payment")


def downgrade() -> None:
    op.drop_column("plans", "archived_at", schema="payment")
