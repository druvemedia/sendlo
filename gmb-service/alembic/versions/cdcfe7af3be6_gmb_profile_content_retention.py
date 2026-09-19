"""gmb_profile_content_retention

Revision ID: cdcfe7af3be6
Revises: 9be8d23cf9a1
Create Date: 2026-09-19 00:00:00.000000

GMB-2 compliance fix: Google's Business Profile API Content policy caps
stored Content at 30 calendar days, with no exemption for resource
identifiers (see app/models/gmb_location.py's module docstring for the
full policy analysis). This migration:

  - makes `google_account_resource`/`google_location_resource` nullable
    (they are cleared to NULL once expired — a locked product decision,
    not exempting identifiers from the Content cap),
  - adds `google_content_expires_at` (one shared expiry timestamp
    governing every Content column on `gmb_locations`),
  - adds `EXPIRED` to `gmb_profile_sync_status_enum`.

`ALTER TYPE ... ADD VALUE` runs fine inside Alembic's transactional DDL
on Postgres 16 as long as the new value isn't referenced in the SAME
transaction (it isn't — no DML here). The downgrade path for removing an
enum value has no direct SQL equivalent; it rebuilds the enum type from
scratch, remapping any 'EXPIRED' rows to 'FAILED' first so the column
cast never fails.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'cdcfe7af3be6'
down_revision: Union[str, None] = '9be8d23cf9a1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column('gmb_locations', 'google_account_resource', existing_type=sa.String(length=255), nullable=True, schema='gmb')
    op.alter_column('gmb_locations', 'google_location_resource', existing_type=sa.String(length=255), nullable=True, schema='gmb')
    op.add_column(
        'gmb_locations', sa.Column('google_content_expires_at', sa.DateTime(timezone=True), nullable=True), schema='gmb'
    )
    op.execute("ALTER TYPE gmb.gmb_profile_sync_status_enum ADD VALUE IF NOT EXISTS 'EXPIRED'")


def downgrade() -> None:
    # Remap any EXPIRED rows before rebuilding the enum without that value.
    op.execute("UPDATE gmb.gmb_locations SET profile_sync_status = 'FAILED' WHERE profile_sync_status = 'EXPIRED'")

    # The column's DEFAULT expression is bound to the (soon-to-be-renamed)
    # enum type object — Postgres refuses the type swap below while that
    # default still references it, so drop and re-apply around it.
    op.execute("ALTER TABLE gmb.gmb_locations ALTER COLUMN profile_sync_status DROP DEFAULT")
    op.execute("ALTER TYPE gmb.gmb_profile_sync_status_enum RENAME TO gmb_profile_sync_status_enum_old")
    old_enum = sa.Enum('PENDING', 'OK', 'FAILED', name='gmb_profile_sync_status_enum', schema='gmb')
    old_enum.create(op.get_bind(), checkfirst=True)
    op.execute(
        "ALTER TABLE gmb.gmb_locations "
        "ALTER COLUMN profile_sync_status TYPE gmb.gmb_profile_sync_status_enum "
        "USING profile_sync_status::text::gmb.gmb_profile_sync_status_enum"
    )
    op.execute(
        "ALTER TABLE gmb.gmb_locations ALTER COLUMN profile_sync_status SET DEFAULT 'PENDING'::gmb.gmb_profile_sync_status_enum"
    )
    op.execute("DROP TYPE gmb.gmb_profile_sync_status_enum_old")

    op.drop_column('gmb_locations', 'google_content_expires_at', schema='gmb')
    op.alter_column('gmb_locations', 'google_location_resource', existing_type=sa.String(length=255), nullable=False, schema='gmb')
    op.alter_column('gmb_locations', 'google_account_resource', existing_type=sa.String(length=255), nullable=False, schema='gmb')
