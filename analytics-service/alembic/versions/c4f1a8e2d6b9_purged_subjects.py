"""purged_subjects: late-event guard for account deletion (Sendlo V1.1)

Additive only: one new table, no existing table or row touched.

Revision ID: c4f1a8e2d6b9
Revises: a0e1c9f3b2d4
Create Date: 2026-11-06 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'c4f1a8e2d6b9'
down_revision: Union[str, None] = 'a0e1c9f3b2d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'purged_subjects',
        sa.Column('subject_hash', sa.String(length=64), nullable=False),
        sa.Column('purged_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('subject_hash'),
        schema='analytics',
    )


def downgrade() -> None:
    # Dropping the table re-opens the late-event gap for every purged user.
    op.drop_table('purged_subjects', schema='analytics')
