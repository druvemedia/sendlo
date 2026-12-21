"""locations.gmb_location_id and review_sessions.source (Task 16, business analytics)

Additive only: two nullable columns, no default, no backfill (no table rewrite). Sessions recorded before this stay
"source not recorded". Code from before this revision ignores both.

Order: run this before the new review-service code, which reads the columns.

Downgrade drops both: links the owners made and recorded sources are then lost.

Revision ID: a6c1e8d3b5f7
Revises: f5e1b3c7a6d2
Create Date: 2026-12-21 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'a6c1e8d3b5f7'
down_revision: Union[str, None] = 'f5e1b3c7a6d2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('locations', sa.Column('gmb_location_id', postgresql.UUID(as_uuid=True), nullable=True),
                  schema='review')
    op.add_column('review_sessions', sa.Column('source', sa.String(length=16), nullable=True), schema='review')


def downgrade() -> None:
    op.drop_column('review_sessions', 'source', schema='review')
    op.drop_column('locations', 'gmb_location_id', schema='review')
