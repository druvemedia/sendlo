"""gmb_owner_services

GMB-11G: the owner service catalog. Purely additive — one new table,
`gmb.gmb_owner_services`: services/offerings the business owner enters in
Sendlo for one location (name, optional description, active flag). It is
Sendlo-owned data — not Google Business Profile Content — so profile syncs and
the Content-retention sweep never touch it, and nothing is written to Google.

  * FK to `gmb.gmb_locations.id` with ON DELETE CASCADE (location-owned config);
  * index on `gmb_location_id`;
  * unique `(gmb_location_id, lower(name))` — one service per name per location,
    compared case-insensitively ("Hair Colour" and "Hair Coloring" stay distinct).

No existing table or row is touched; no backfill. Downgrade drops exactly what
upgrade added.

Revision ID: c5e8a2f71d09
Revises: a7c2e5d91b34
Create Date: 2026-10-01 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'c5e8a2f71d09'
down_revision: Union[str, None] = 'a7c2e5d91b34'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_T = 'gmb_owner_services'


def upgrade() -> None:
    op.create_table(
        _T,
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('gmb_location_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('description', sa.String(length=300), nullable=True),
        sa.Column('active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )
    op.create_index('ix_gmb_gmb_owner_services_gmb_location_id', _T, ['gmb_location_id'], schema='gmb')
    op.create_index(
        'uq_gmb_owner_services_location_lower_name', _T, ['gmb_location_id', sa.text('lower(name)')],
        unique=True, schema='gmb',
    )


def downgrade() -> None:
    op.drop_index('uq_gmb_owner_services_location_lower_name', table_name=_T, schema='gmb')
    op.drop_index('ix_gmb_gmb_owner_services_gmb_location_id', table_name=_T, schema='gmb')
    op.drop_table(_T, schema='gmb')
