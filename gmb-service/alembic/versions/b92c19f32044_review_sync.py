"""review_sync

Revision ID: b92c19f32044
Revises: 0081fdd5e141
Create Date: 2026-08-21 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'b92c19f32044'
down_revision: Union[str, None] = '0081fdd5e141'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # --- gmb_locations: review-sync scheduling columns (Phase 2) ---
    review_sync_status_enum = sa.Enum(
        'PENDING', 'OK', 'PARTIAL', 'FAILED', name='review_sync_status_enum', schema='gmb'
    )
    review_sync_status_enum.create(op.get_bind(), checkfirst=True)

    op.add_column('gmb_locations', sa.Column('last_review_sync_at', sa.DateTime(timezone=True), nullable=True), schema='gmb')
    op.add_column('gmb_locations', sa.Column('next_review_sync_at', sa.DateTime(timezone=True), nullable=True), schema='gmb')
    op.add_column(
        'gmb_locations',
        sa.Column(
            'review_sync_status', review_sync_status_enum,
            server_default='PENDING', nullable=False,
        ),
        schema='gmb',
    )
    op.add_column('gmb_locations', sa.Column('last_review_sync_error', sa.String(length=1000), nullable=True), schema='gmb')
    op.create_index(
        op.f('ix_gmb_gmb_locations_next_review_sync_at'), 'gmb_locations', ['next_review_sync_at'],
        unique=False, schema='gmb',
    )

    # --- gmb_reviews (Phase 2) ---
    op.create_table(
        'gmb_reviews',
        sa.Column('gmb_location_id', sa.UUID(), nullable=False),
        sa.Column('google_review_id', sa.String(length=255), nullable=False),
        sa.Column('google_review_resource', sa.String(length=512), nullable=False),
        sa.Column('reviewer_display_name', sa.String(length=255), nullable=True),
        sa.Column('reviewer_profile_photo_url', sa.String(length=2048), nullable=True),
        sa.Column('comment', sa.Text(), nullable=True),
        sa.Column('google_reply_comment', sa.Text(), nullable=True),
        sa.Column('reviewer_anonymous', sa.Boolean(), nullable=True),
        sa.Column('star_rating', sa.SmallInteger(), nullable=True),
        sa.Column('google_create_time', sa.DateTime(timezone=True), nullable=False),
        sa.Column('google_update_time', sa.DateTime(timezone=True), nullable=False),
        sa.Column('google_reply_update_time', sa.DateTime(timezone=True), nullable=True),
        sa.Column('google_reply_state', sa.String(length=64), nullable=True),
        sa.Column('google_policy_violation', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('google_review_reply_url', sa.String(length=2048), nullable=True),
        sa.Column('reply_state', sa.String(length=32), server_default='DISCOVERED', nullable=False),
        sa.Column('last_synced_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('content_retention_expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('content_purged_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id']),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )
    op.create_index(
        'ix_gmb_reviews_location_google_id', 'gmb_reviews', ['gmb_location_id', 'google_review_id'],
        unique=True, schema='gmb',
    )
    op.create_index(
        op.f('ix_gmb_gmb_reviews_gmb_location_id'), 'gmb_reviews', ['gmb_location_id'], unique=False, schema='gmb'
    )
    op.create_index(
        op.f('ix_gmb_gmb_reviews_google_update_time'), 'gmb_reviews', ['google_update_time'], unique=False, schema='gmb'
    )
    op.create_index(
        op.f('ix_gmb_gmb_reviews_content_retention_expires_at'), 'gmb_reviews', ['content_retention_expires_at'],
        unique=False, schema='gmb',
    )


def downgrade() -> None:
    op.drop_index(op.f('ix_gmb_gmb_reviews_content_retention_expires_at'), table_name='gmb_reviews', schema='gmb')
    op.drop_index(op.f('ix_gmb_gmb_reviews_google_update_time'), table_name='gmb_reviews', schema='gmb')
    op.drop_index(op.f('ix_gmb_gmb_reviews_gmb_location_id'), table_name='gmb_reviews', schema='gmb')
    op.drop_index('ix_gmb_reviews_location_google_id', table_name='gmb_reviews', schema='gmb')
    op.drop_table('gmb_reviews', schema='gmb')

    op.drop_index(op.f('ix_gmb_gmb_locations_next_review_sync_at'), table_name='gmb_locations', schema='gmb')
    op.drop_column('gmb_locations', 'last_review_sync_error', schema='gmb')
    op.drop_column('gmb_locations', 'review_sync_status', schema='gmb')
    op.drop_column('gmb_locations', 'next_review_sync_at', schema='gmb')
    op.drop_column('gmb_locations', 'last_review_sync_at', schema='gmb')

    sa.Enum(name='review_sync_status_enum', schema='gmb').drop(op.get_bind(), checkfirst=True)
