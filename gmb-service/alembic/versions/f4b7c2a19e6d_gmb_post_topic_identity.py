"""gmb_post_topic_identity

GMB-10B-2: three purely additive, nullable columns on
`gmb_post_generation_attempts` — `topic_kind`/`topic_key`/`topic_label`,
the structured record of WHAT REAL TOPIC (owner-supplied, a Google
service item, or the Google primary category) drove one post-generation
attempt, plus a composite index supporting the least-recently-used
rotation query. See `GmbPostGenerationAttempt`'s own module docstring for
the exact value semantics.

Nothing existing is altered, dropped, or renamed; no new table; no
cross-schema FK. Existing rows get `NULL` for all three (never
backfilled/guessed — a pre-GMB-10B-2 row's real topic cannot be
reconstructed from its generated title/body).

Revision ID: f4b7c2a19e6d
Revises: d3e8a4f6c912
Create Date: 2026-09-24 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'f4b7c2a19e6d'
down_revision: Union[str, None] = 'd3e8a4f6c912'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'gmb_post_generation_attempts',
        sa.Column('topic_kind', sa.String(length=32), nullable=True),
        schema='gmb',
    )
    op.add_column(
        'gmb_post_generation_attempts',
        sa.Column('topic_key', sa.String(length=512), nullable=True),
        schema='gmb',
    )
    op.add_column(
        'gmb_post_generation_attempts',
        sa.Column('topic_label', sa.Text(), nullable=True),
        schema='gmb',
    )
    op.create_index(
        'ix_gmb_post_generation_attempts_location_topic_key_created',
        'gmb_post_generation_attempts',
        ['gmb_location_id', 'topic_key', 'created_at'],
        unique=False,
        schema='gmb',
    )


def downgrade() -> None:
    op.drop_index(
        'ix_gmb_post_generation_attempts_location_topic_key_created',
        table_name='gmb_post_generation_attempts',
        schema='gmb',
    )
    op.drop_column('gmb_post_generation_attempts', 'topic_label', schema='gmb')
    op.drop_column('gmb_post_generation_attempts', 'topic_key', schema='gmb')
    op.drop_column('gmb_post_generation_attempts', 'topic_kind', schema='gmb')
