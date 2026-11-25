"""purged_subjects: late-event guard for account deletion (H1, 2026-11-25)

Additive only: one new table `usage.purged_subjects (subject_hash PK, purged_at)`,
the same shape as `analytics.purged_subjects`. No existing table or row touched.
Downgrade drops it (late events could then recreate usage rows for purged users
again — the pre-H1 behaviour).

Revision ID: c7d2e9f4a1b3
Revises: a1f4c8e2b6d3
Create Date: 2026-11-25 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c7d2e9f4a1b3"
down_revision: Union[str, None] = "a1f4c8e2b6d3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "purged_subjects",
        sa.Column("subject_hash", sa.String(length=64), nullable=False),
        sa.Column("purged_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("subject_hash"),
        schema="usage",
    )


def downgrade() -> None:
    op.drop_table("purged_subjects", schema="usage")
