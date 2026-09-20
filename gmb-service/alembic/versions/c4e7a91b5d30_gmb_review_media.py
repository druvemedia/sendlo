"""gmb_review_media

GMB-9A: adds `gmb_reviews.review_media_items`, the normalized list of a
review's photos/videos (Google v4 `reviewMediaItems[]`). NOT NULL with a
`'[]'::jsonb` server default, so existing rows read as "no media" until the
next review sync populates them — no backfill needed, and this migration is
purely additive (nothing existing is altered or dropped).

Revision ID: c4e7a91b5d30
Revises: 2073b0afcbeb
Create Date: 2026-09-20 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'c4e7a91b5d30'
down_revision: Union[str, None] = '2073b0afcbeb'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'gmb_reviews',
        sa.Column(
            'review_media_items',
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        schema='gmb',
    )


def downgrade() -> None:
    op.drop_column('gmb_reviews', 'review_media_items', schema='gmb')
