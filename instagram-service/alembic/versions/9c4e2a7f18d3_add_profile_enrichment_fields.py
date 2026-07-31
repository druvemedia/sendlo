"""add profile enrichment fields

Revision ID: 9c4e2a7f18d3
Revises: f3a7c2e91d4b
Create Date: 2026-07-31 00:00:00.000000

Foundation Sprint, Feature 1: fetch and store profile_picture_url,
followers_count, media_count, name, biography, website alongside the
existing username/account_type — all nullable, additive only.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '9c4e2a7f18d3'
down_revision: Union[str, None] = 'f3a7c2e91d4b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('instagram_accounts', sa.Column('name', sa.String(length=255), nullable=True), schema='instagram')
    op.add_column(
        'instagram_accounts',
        sa.Column('profile_picture_url', sa.String(length=2048), nullable=True),
        schema='instagram',
    )
    op.add_column(
        'instagram_accounts', sa.Column('followers_count', sa.Integer(), nullable=True), schema='instagram'
    )
    op.add_column(
        'instagram_accounts', sa.Column('media_count', sa.Integer(), nullable=True), schema='instagram'
    )
    op.add_column(
        'instagram_accounts', sa.Column('biography', sa.String(length=500), nullable=True), schema='instagram'
    )
    op.add_column(
        'instagram_accounts', sa.Column('website', sa.String(length=2048), nullable=True), schema='instagram'
    )
    op.add_column(
        'instagram_accounts',
        sa.Column('profile_refreshed_at', sa.DateTime(timezone=True), nullable=True),
        schema='instagram',
    )


def downgrade() -> None:
    op.drop_column('instagram_accounts', 'profile_refreshed_at', schema='instagram')
    op.drop_column('instagram_accounts', 'website', schema='instagram')
    op.drop_column('instagram_accounts', 'biography', schema='instagram')
    op.drop_column('instagram_accounts', 'media_count', schema='instagram')
    op.drop_column('instagram_accounts', 'followers_count', schema='instagram')
    op.drop_column('instagram_accounts', 'profile_picture_url', schema='instagram')
    op.drop_column('instagram_accounts', 'name', schema='instagram')
