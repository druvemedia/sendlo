"""gmb_profile_sync

Revision ID: 9be8d23cf9a1
Revises: 241902ba5f44
Create Date: 2026-09-19 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '9be8d23cf9a1'
down_revision: Union[str, None] = '241902ba5f44'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # --- gmb_locations: Google profile-sync columns (GMB-2) ---
    gmb_profile_sync_status_enum = sa.Enum(
        'PENDING', 'OK', 'FAILED', name='gmb_profile_sync_status_enum', schema='gmb'
    )
    gmb_profile_sync_status_enum.create(op.get_bind(), checkfirst=True)

    op.add_column('gmb_locations', sa.Column('phone_number', sa.String(length=64), nullable=True), schema='gmb')
    op.add_column('gmb_locations', sa.Column('website_uri', sa.String(length=2048), nullable=True), schema='gmb')
    op.add_column('gmb_locations', sa.Column('primary_category_name', sa.String(length=255), nullable=True), schema='gmb')
    op.add_column(
        'gmb_locations', sa.Column('regular_hours', postgresql.JSONB(astext_type=sa.Text()), nullable=True), schema='gmb'
    )
    op.add_column('gmb_locations', sa.Column('business_status', sa.String(length=64), nullable=True), schema='gmb')
    op.add_column('gmb_locations', sa.Column('place_id', sa.String(length=255), nullable=True), schema='gmb')
    op.add_column('gmb_locations', sa.Column('last_profile_synced_at', sa.DateTime(timezone=True), nullable=True), schema='gmb')
    op.add_column(
        'gmb_locations',
        sa.Column(
            'profile_sync_status', gmb_profile_sync_status_enum,
            server_default='PENDING', nullable=False,
        ),
        schema='gmb',
    )
    op.add_column('gmb_locations', sa.Column('profile_sync_error', sa.String(length=1000), nullable=True), schema='gmb')


def downgrade() -> None:
    op.drop_column('gmb_locations', 'profile_sync_error', schema='gmb')
    op.drop_column('gmb_locations', 'profile_sync_status', schema='gmb')
    op.drop_column('gmb_locations', 'last_profile_synced_at', schema='gmb')
    op.drop_column('gmb_locations', 'place_id', schema='gmb')
    op.drop_column('gmb_locations', 'business_status', schema='gmb')
    op.drop_column('gmb_locations', 'regular_hours', schema='gmb')
    op.drop_column('gmb_locations', 'primary_category_name', schema='gmb')
    op.drop_column('gmb_locations', 'website_uri', schema='gmb')
    op.drop_column('gmb_locations', 'phone_number', schema='gmb')

    sa.Enum(name='gmb_profile_sync_status_enum', schema='gmb').drop(op.get_bind(), checkfirst=True)
