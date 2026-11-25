"""purged_subjects: late-event guard for account deletion (H1 / M-1, 2026-11-25)

Additive only: one new table `notification.purged_subjects (subject_hash PK,
purged_at)`, the same shape as `analytics.purged_subjects` and
`usage.purged_subjects`. No existing table or row touched. Downgrade drops it
(late events could then recreate notification rows for purged users again —
the pre-H1 behaviour).

Revision ID: a7c3e9f1d2b5
Revises: e6f3d8e5c7b1
Create Date: 2026-11-25 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a7c3e9f1d2b5"
down_revision: Union[str, None] = "e6f3d8e5c7b1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "purged_subjects",
        sa.Column("subject_hash", sa.String(length=64), nullable=False),
        sa.Column("purged_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("subject_hash"),
        schema="notification",
    )


def downgrade() -> None:
    op.drop_table("purged_subjects", schema="notification")
