"""add creator_media table

Revision ID: 7b1e5f4a92c6
Revises: 9c4e2a7f18d3
Create Date: 2026-07-31 00:00:00.000000

Foundation Sprint, Feature 2: a synced copy of a creator's own Instagram
media (posts/reels/videos), kept locally so automations can reference a
specific post (Feature 3, later) without a live Graph call per match, and
so the dashboard can list media without hitting Meta per page view.

Named `creator_media`/`platform_media_id` (not `instagram_media`) so a
future platform is an additive `platform` enum value, not a rename.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


# revision identifiers, used by Alembic.
revision: str = '7b1e5f4a92c6'
down_revision: Union[str, None] = '9c4e2a7f18d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'creator_media',
        sa.Column(
            'platform',
            sa.Enum('INSTAGRAM', name='platform_enum', schema='instagram'),
            server_default='INSTAGRAM',
            nullable=False,
        ),
        sa.Column('creator_id', sa.UUID(), nullable=False),
        sa.Column('instagram_account_id', sa.UUID(), nullable=False),
        sa.Column('platform_media_id', sa.String(length=255), nullable=False),
        sa.Column('caption', sa.Text(), nullable=True),
        sa.Column('media_type', sa.String(length=50), nullable=True),
        sa.Column('media_product_type', sa.String(length=50), nullable=True),
        sa.Column('media_url', sa.String(length=2048), nullable=True),
        sa.Column('thumbnail_url', sa.String(length=2048), nullable=True),
        sa.Column('permalink', sa.String(length=2048), nullable=True),
        sa.Column('posted_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('like_count', sa.Integer(), nullable=True),
        sa.Column('comments_count', sa.Integer(), nullable=True),
        sa.Column('payload', JSONB(), server_default='{}', nullable=False),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('platform', 'platform_media_id', name='uq_creator_media_platform_media_id'),
        schema='instagram',
    )
    op.create_index(
        'ix_creator_media_account_posted_at', 'creator_media',
        ['instagram_account_id', 'posted_at'], unique=False, schema='instagram',
    )
    op.create_index(
        op.f('ix_instagram_creator_media_creator_id'), 'creator_media', ['creator_id'],
        unique=False, schema='instagram',
    )
    op.create_index(
        op.f('ix_instagram_creator_media_instagram_account_id'), 'creator_media',
        ['instagram_account_id'], unique=False, schema='instagram',
    )


def downgrade() -> None:
    op.drop_index(
        op.f('ix_instagram_creator_media_instagram_account_id'),
        table_name='creator_media', schema='instagram',
    )
    op.drop_index(op.f('ix_instagram_creator_media_creator_id'), table_name='creator_media', schema='instagram')
    op.drop_index('ix_creator_media_account_posted_at', table_name='creator_media', schema='instagram')
    op.drop_table('creator_media', schema='instagram')
    sa.Enum(name='platform_enum', schema='instagram').drop(op.get_bind(), checkfirst=True)
