"""gmb_post_structured_cta

Revision ID: a1f3c9d7e082
Revises: 6083f7bb5d41
Create Date: 2026-09-19 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'a1f3c9d7e082'
down_revision: Union[str, None] = '6083f7bb5d41'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# GMB-8: structured callToAction (owner-input-only) — see
# `GmbPostGenerationAttempt`'s own module docstring. All nullable, no
# defaults, no backfill: NULL means "no structured CTA," which is the
# correct state for every pre-GMB-8 row. Deliberately no generation-stage
# columns (the AI never produces one) — same additive-only shape as
# `6083f7bb5d41`.
_NEW_COLUMNS = [
    ('edited_cta_action_type', sa.String(length=32)),
    ('edited_cta_url', sa.String(length=2048)),
    ('approved_cta_action_type', sa.String(length=32)),
    ('approved_cta_url', sa.String(length=2048)),
]


def upgrade() -> None:
    for name, col_type in _NEW_COLUMNS:
        op.add_column(
            'gmb_post_generation_attempts',
            sa.Column(name, col_type, nullable=True),
            schema='gmb',
        )


def downgrade() -> None:
    for name, _col_type in reversed(_NEW_COLUMNS):
        op.drop_column('gmb_post_generation_attempts', name, schema='gmb')
