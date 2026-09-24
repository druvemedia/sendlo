"""gmb_post_thumbnail_image

GMB-10D: purely additive, nullable columns.

  * `gmb_post_generation_attempts.image_*` — provenance + storage reference
    for the (at most one) AI-generated thumbnail of a post attempt, plus an
    index supporting the image-retention sweep. See
    `GmbPostGenerationAttempt`'s module docstring / `GmbPostImageStatus`.
  * `gmb_business_context.logo_object_key` — the verified brand-logo storage
    key used for deterministic logo composition (no writer exists yet).

Nothing existing is altered, dropped or renamed; no new table; no
cross-schema FK. Existing rows get NULL for every new column (never
backfilled — a pre-GMB-10D attempt simply has no image state).

Revision ID: a9c3e5d7b214
Revises: f4b7c2a19e6d
Create Date: 2026-09-25 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'a9c3e5d7b214'
down_revision: Union[str, None] = 'f4b7c2a19e6d'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_T = 'gmb_post_generation_attempts'
_COLUMNS = [
    sa.Column('image_status', sa.String(length=32), nullable=True),
    sa.Column('image_origin', sa.String(length=32), nullable=True),
    sa.Column('image_provider', sa.String(length=64), nullable=True),
    sa.Column('image_model', sa.String(length=128), nullable=True),
    sa.Column('image_object_key', sa.String(length=255), nullable=True),
    sa.Column('image_content_type', sa.String(length=64), nullable=True),
    sa.Column('image_width', sa.Integer(), nullable=True),
    sa.Column('image_height', sa.Integer(), nullable=True),
    sa.Column('image_size_bytes', sa.Integer(), nullable=True),
    sa.Column('image_logo_applied', sa.Boolean(), nullable=True),
    sa.Column('image_error_kind', sa.String(length=32), nullable=True),
    sa.Column('image_generated_at', sa.DateTime(timezone=True), nullable=True),
]


def upgrade() -> None:
    for column in _COLUMNS:
        op.add_column(_T, column.copy(), schema='gmb')
    op.create_index(
        'ix_gmb_post_generation_attempts_image_retention',
        _T,
        ['image_status', 'image_generated_at'],
        unique=False,
        schema='gmb',
    )
    op.add_column(
        'gmb_business_context',
        sa.Column('logo_object_key', sa.String(length=512), nullable=True),
        schema='gmb',
    )


def downgrade() -> None:
    op.drop_column('gmb_business_context', 'logo_object_key', schema='gmb')
    op.drop_index('ix_gmb_post_generation_attempts_image_retention', table_name=_T, schema='gmb')
    for column in reversed(_COLUMNS):
        op.drop_column(_T, column.name, schema='gmb')
