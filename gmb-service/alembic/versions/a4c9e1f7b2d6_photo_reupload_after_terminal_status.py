"""gmb_location_photos: a FAILED or REMOVED photo no longer blocks uploading the same file again (audit PH-02)

Replaces the unique index on (gmb_location_id, content_sha256) with one that ignores FAILED and REMOVED rows. No row
changes. The new index is narrower than the old one, so building it can't fail on existing data; it is created before
the old one is dropped, so duplicates are refused throughout.

Order: run this before the new code. The old code stays stricter than the index and keeps working; the new code on the
old index refuses a re-upload as a duplicate, as before. Both statements lock writes to `gmb_location_photos` briefly
(the table only has rows where GMB_LOCATION_PHOTOS_ENABLED has been on).

Downgrade restores the old index. It fails, changing nothing, if a file has been uploaded again by then: choosing which
photo record to delete is not this migration's decision.

Revision ID: a4c9e1f7b2d6
Revises: f2b7d9e4c3a8
Create Date: 2026-12-17 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'a4c9e1f7b2d6'
down_revision: Union[str, None] = 'f2b7d9e4c3a8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE, _COLUMNS = 'gmb_location_photos', ['gmb_location_id', 'content_sha256']
_OLD, _NEW = 'uq_gmb_location_photos_location_sha256', 'uq_gmb_location_photos_active_sha256'


def upgrade() -> None:
    op.create_index(_NEW, _TABLE, _COLUMNS, unique=True, schema='gmb',
                    postgresql_where=sa.text("status NOT IN ('FAILED', 'REMOVED')"))
    op.drop_index(_OLD, table_name=_TABLE, schema='gmb')


def downgrade() -> None:
    op.create_index(_OLD, _TABLE, _COLUMNS, unique=True, schema='gmb')
    op.drop_index(_NEW, table_name=_TABLE, schema='gmb')
