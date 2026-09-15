"""business branding images (logo + welcome/banner)

Revision ID: c7f4a01e8b53
Revises: f6a2b8d43c91
Create Date: 2026-09-15 00:00:00.000000

Adds two nullable columns to `businesses` for owner-managed branding assets
shown on the public collector's landing screen: `logo_url` and
`welcome_image_url`. Both store a full public URL through the
`/business-images/` Nginx proxy (see `BusinessImageService` /
`sendlo_shared.storage.MinioObjectStorage`), never a raw MinIO URL and
never image bytes. Purely additive — no backfill, no existing data
touched, `NULL` simply means "no image set yet".
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c7f4a01e8b53"
down_revision: Union[str, None] = "f6a2b8d43c91"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "review"


def upgrade() -> None:
    op.add_column(
        "businesses",
        sa.Column("logo_url", sa.String(length=2048), nullable=True),
        schema=SCHEMA,
    )
    op.add_column(
        "businesses",
        sa.Column("welcome_image_url", sa.String(length=2048), nullable=True),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_column("businesses", "welcome_image_url", schema=SCHEMA)
    op.drop_column("businesses", "logo_url", schema=SCHEMA)
