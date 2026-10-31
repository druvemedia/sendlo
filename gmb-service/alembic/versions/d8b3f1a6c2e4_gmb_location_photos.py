"""gmb_location_photos

GMB-PHOTOS-1: owner-uploaded business photos, published to the location's Google media.
Purely additive:

  * new table `gmb.gmb_location_photo_batches` — one row per upload request (owner,
    location, category, per-file rejections, optional hashed `Idempotency-Key`);
    UNIQUE (created_by_user_id, gmb_location_id, idempotency_key_hash) WHERE the key is set;
  * new table `gmb.gmb_location_photos` — one row per accepted file (private copy +
    Google publication state); UNIQUE (gmb_location_id, content_sha256) so the same file
    is never queued twice for one location; indexes for the worker's queue scan, the
    per-location listing, batch progress and the Content-retention sweep;
  * FKs: both tables -> `gmb_locations` ON DELETE CASCADE; photo -> batch ON DELETE SET NULL.

No existing table or row changes. Deploy order: run this migration BEFORE starting the
gmb-service API / `gmb-location-photo-worker` version that uses the tables (the old code
ignores them, so migrating first is safe). The feature itself stays off until
GMB_LOCATION_PHOTOS_ENABLED=true.

Downgrade drops both tables. It does NOT delete the private objects in the
`gmb-location-photos` bucket or any photo already published to Google — empty the bucket
separately if the feature is being removed for good.

Revision ID: d8b3f1a6c2e4
Revises: c6e2f9a4b8d1
Create Date: 2026-10-31 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'd8b3f1a6c2e4'
down_revision: Union[str, None] = 'c6e2f9a4b8d1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_B = 'gmb_location_photo_batches'
_P = 'gmb_location_photos'


def upgrade() -> None:
    op.create_table(
        _B,
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('gmb_location_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_by_user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('category', sa.String(length=32), nullable=False),
        sa.Column('file_count', sa.SmallInteger(), nullable=False),
        sa.Column('rejected', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"),
                  nullable=False),
        sa.Column('idempotency_key_hash', sa.String(length=64), nullable=True),
        sa.Column('request_fingerprint', sa.String(length=64), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )
    op.create_index('uq_gmb_location_photo_batches_idempotency', _B,
                    ['created_by_user_id', 'gmb_location_id', 'idempotency_key_hash'], unique=True, schema='gmb',
                    postgresql_where=sa.text('idempotency_key_hash IS NOT NULL'))
    op.create_index('ix_gmb_location_photo_batches_location', _B, ['gmb_location_id', 'created_at'], schema='gmb')

    op.create_table(
        _P,
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('gmb_location_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('batch_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('batch_index', sa.SmallInteger(), nullable=True),
        sa.Column('uploaded_by_user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('category', sa.String(length=32), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('object_key', sa.String(length=255), nullable=True),
        sa.Column('content_sha256', sa.String(length=64), nullable=False),
        sa.Column('original_filename', sa.String(length=255), nullable=True),
        sa.Column('width', sa.Integer(), nullable=False),
        sa.Column('height', sa.Integer(), nullable=False),
        sa.Column('size_bytes', sa.Integer(), nullable=False),
        sa.Column('google_media_name', sa.String(length=255), nullable=True),
        sa.Column('google_content_expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('google_create_started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('removed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('removal_source', sa.String(length=16), nullable=True),
        sa.Column('failure_reason', sa.String(length=48), nullable=True),
        sa.Column('failure_message', sa.String(length=500), nullable=True),
        sa.Column('failure_retryable', sa.Boolean(), nullable=True),
        sa.Column('attempt_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('claim_token', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('claimed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['batch_id'], ['gmb.gmb_location_photo_batches.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )
    op.create_index('uq_gmb_location_photos_location_sha256', _P, ['gmb_location_id', 'content_sha256'],
                    unique=True, schema='gmb')
    op.create_index('ix_gmb_location_photos_location_created', _P, ['gmb_location_id', 'created_at'], schema='gmb')
    op.create_index('ix_gmb_location_photos_batch_id', _P, ['batch_id'], schema='gmb')
    op.create_index('ix_gmb_location_photos_status_next_attempt', _P, ['status', 'next_attempt_at'], schema='gmb')
    op.create_index('ix_gmb_location_photos_google_expiry', _P, ['google_content_expires_at'], schema='gmb',
                    postgresql_where=sa.text('google_content_expires_at IS NOT NULL'))


def downgrade() -> None:
    op.drop_index('ix_gmb_location_photos_google_expiry', table_name=_P, schema='gmb')
    op.drop_index('ix_gmb_location_photos_status_next_attempt', table_name=_P, schema='gmb')
    op.drop_index('ix_gmb_location_photos_batch_id', table_name=_P, schema='gmb')
    op.drop_index('ix_gmb_location_photos_location_created', table_name=_P, schema='gmb')
    op.drop_index('uq_gmb_location_photos_location_sha256', table_name=_P, schema='gmb')
    op.drop_table(_P, schema='gmb')
    op.drop_index('ix_gmb_location_photo_batches_location', table_name=_B, schema='gmb')
    op.drop_index('uq_gmb_location_photo_batches_idempotency', table_name=_B, schema='gmb')
    op.drop_table(_B, schema='gmb')
