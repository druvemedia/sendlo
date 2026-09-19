"""gmb_post_approval_publishing

Revision ID: 6083f7bb5d41
Revises: bda7a32f6b90
Create Date: 2026-09-19 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '6083f7bb5d41'
down_revision: Union[str, None] = 'bda7a32f6b90'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_NEW_COLUMNS = [
    ('workflow_status', sa.String(length=32)),
    ('edited_title', sa.Text()),
    ('edited_body', sa.Text()),
    ('edited_cta_text', sa.String(length=255)),
    ('edited_at', sa.DateTime(timezone=True)),
    ('approved_title', sa.Text()),
    ('approved_body', sa.Text()),
    ('approved_cta_text', sa.String(length=255)),
    ('approved_at', sa.DateTime(timezone=True)),
    ('publish_attempted_at', sa.DateTime(timezone=True)),
    ('published_at', sa.DateTime(timezone=True)),
    ('publish_error', sa.String(length=1000)),
    ('google_post_resource_id', sa.String(length=255)),
    ('google_post_content_expires_at', sa.DateTime(timezone=True)),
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
