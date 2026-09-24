"""gmb_location_service_items

GMB-10B-1: one purely additive, nullable JSONB column on `gmb_locations` —
`service_items`, the location's own normalized snapshot of Google's
`serviceItems` (structured + free-form), synced via the existing
enable/refresh profile-sync path (`LocationService._sync_profile`). Same
structured-data storage precedent as `regular_hours` (added in
`9be8d23cf9a1_gmb_profile_sync`): a single nullable JSONB column, no new
table, no relational per-service-item rows.

Nothing existing is altered, dropped, or renamed. Existing rows get NULL
(untouched) until their next successful profile sync. Fully reversible.

Revision ID: d3e8a4f6c912
Revises: c7a2f5e91b04
Create Date: 2026-09-24 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'd3e8a4f6c912'
down_revision: Union[str, None] = 'c7a2f5e91b04'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'gmb_locations',
        sa.Column('service_items', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        schema='gmb',
    )


def downgrade() -> None:
    op.drop_column('gmb_locations', 'service_items', schema='gmb')
