"""gmb_post_series_create_keys

Idempotency for `POST /gmb/locations/{location_id}/post-series`. Purely additive:

  * new table `gmb.gmb_post_series_create_keys` — one row per series created WITH an
    `Idempotency-Key`, written in the same transaction as that series;
  * UNIQUE index on (user_id, gmb_location_id, key_hash): one key creates at most one series
    per user and location, enforced by the database;
  * FKs: `series_id` -> `gmb_post_series` and `gmb_location_id` -> `gmb_locations`, both ON
    DELETE CASCADE (a record never outlives its series or location).

No existing table or row changes. Creates without the header behave exactly as before.
Deploy order: run this migration BEFORE starting the gmb-service API version that writes
the table (the old API ignores it, so migrating first is safe).

Downgrade drops the table (and with it every stored key — clients replaying an old key
after a downgrade would create a new series, exactly as before this revision).

Revision ID: c6e2f9a4b8d1
Revises: a9d4e2f7c1b3
Create Date: 2026-10-29 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'c6e2f9a4b8d1'
down_revision: Union[str, None] = 'a9d4e2f7c1b3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_T = 'gmb_post_series_create_keys'


def upgrade() -> None:
    op.create_table(
        _T,
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('gmb_location_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('key_hash', sa.String(length=64), nullable=False),
        sa.Column('request_fingerprint', sa.String(length=80), nullable=False),
        sa.Column('series_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('response_status', sa.SmallInteger(), nullable=False),
        sa.Column('response_body', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['series_id'], ['gmb.gmb_post_series.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )
    op.create_index('uq_gmb_post_series_create_keys_scope', _T, ['user_id', 'gmb_location_id', 'key_hash'],
                    unique=True, schema='gmb')
    op.create_index('ix_gmb_post_series_create_keys_series_id', _T, ['series_id'], schema='gmb')


def downgrade() -> None:
    op.drop_index('ix_gmb_post_series_create_keys_series_id', table_name=_T, schema='gmb')
    op.drop_index('uq_gmb_post_series_create_keys_scope', table_name=_T, schema='gmb')
    op.drop_table(_T, schema='gmb')
