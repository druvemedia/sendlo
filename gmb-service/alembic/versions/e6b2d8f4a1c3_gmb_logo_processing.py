"""gmb_logo_processing

GMB-12G-2: four purely additive, nullable columns on `gmb_business_context`
describing the deterministic local processing of the owner's logo (see
`GmbBusinessContext`'s model comments):

  * `logo_cutout_object_key` — the derived composite-ready PNG in the same
    PRIVATE logo bucket (`{location}/{uuid}.cutout.png`), or NULL.
  * `logo_processing_status` — TRANSPARENT_ORIGINAL | BACKGROUND_REMOVED |
    BACKGROUND_KEPT | FAILED; NULL = not processed yet (derived lazily).
  * `logo_luminance` — luma (0-255) of the logo's content pixels.
  * `logo_content_box` — trimmed content bounds + canvas size (JSON).

Nothing existing is altered or dropped; no backfill (existing logos are
processed lazily, once, on first image use). The downgrade drops exactly these
four columns; derived objects already written stay in the private bucket and
are removed by the next replace/remove of that logo.

Revision ID: e6b2d8f4a1c3
Revises: d4a7f3c9e281
Create Date: 2026-10-02 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'e6b2d8f4a1c3'
down_revision: Union[str, None] = 'd4a7f3c9e281'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_T = 'gmb_business_context'


def upgrade() -> None:
    op.add_column(_T, sa.Column('logo_cutout_object_key', sa.String(length=512), nullable=True), schema='gmb')
    op.add_column(_T, sa.Column('logo_processing_status', sa.String(length=32), nullable=True), schema='gmb')
    op.add_column(_T, sa.Column('logo_luminance', sa.Float(), nullable=True), schema='gmb')
    op.add_column(_T, sa.Column('logo_content_box', postgresql.JSONB(astext_type=sa.Text()), nullable=True), schema='gmb')


def downgrade() -> None:
    op.drop_column(_T, 'logo_content_box', schema='gmb')
    op.drop_column(_T, 'logo_luminance', schema='gmb')
    op.drop_column(_T, 'logo_processing_status', schema='gmb')
    op.drop_column(_T, 'logo_cutout_object_key', schema='gmb')
