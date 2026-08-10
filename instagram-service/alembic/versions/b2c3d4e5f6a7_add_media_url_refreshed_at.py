"""add media_url_refreshed_at to creator_media

Revision ID: b2c3d4e5f6a7
Revises: a1b2c3d4e5f6
Create Date: 2026-08-10 00:00:00.000000

Adds `media_url_refreshed_at` to `creator_media` — when `media_url`/
`thumbnail_url` were last re-fetched from Meta. NULL for every existing row
(never refreshed), which is exactly what makes the new
`media_url_refresh_worker` treat all pre-existing media as due for its
first pass — no separate backfill script needed.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b2c3d4e5f6a7'
down_revision: Union[str, None] = 'a1b2c3d4e5f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'creator_media',
        sa.Column('media_url_refreshed_at', sa.DateTime(timezone=True), nullable=True),
        schema='instagram',
    )


def downgrade() -> None:
    op.drop_column('creator_media', 'media_url_refreshed_at', schema='instagram')
