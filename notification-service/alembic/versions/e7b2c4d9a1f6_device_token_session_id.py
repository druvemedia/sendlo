"""M-A Phase 2: bind each device registration to the sign-in session that made it

Upgrade:
- device_tokens.session_id: nullable UUID, no default, no backfill (the session of an existing row is
  unknown). Every successful registration from the Phase 2 code on writes the access token's `sid`
  here, on insert and on re-registration, so an existing row is bound the next time its device
  registers. No foreign key: sessions live in auth-service's schema.
- ix_device_tokens_user_session (user_id, session_id): the consumer switches rows off by user and
  session (`auth.session_revoked`, `kept_session_id`).

Rows left NULL are "session unknown": every revocation of that user switches them off (see
docs/notifications/PUSH_SESSION_VALIDATION.md, "Rows without a session").

Downgrade: drops the index and the column. Rows keep every other value; the Phase 1 session check
and per-user lock do not use the column.

The table is small (production: 0 device tokens on 2026-12-22), so plain ADD COLUMN (no rewrite: a
nullable column without a default) and CREATE INDEX are used.

Revision ID: e7b2c4d9a1f6
Revises: d3e8b1f5a7c4
Create Date: 2026-12-24 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'e7b2c4d9a1f6'
down_revision: Union[str, None] = 'd3e8b1f5a7c4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "notification"


def upgrade() -> None:
    op.add_column(
        'device_tokens', sa.Column('session_id', postgresql.UUID(as_uuid=True), nullable=True), schema=SCHEMA
    )
    op.create_index(
        'ix_device_tokens_user_session', 'device_tokens', ['user_id', 'session_id'], schema=SCHEMA
    )


def downgrade() -> None:
    op.drop_index('ix_device_tokens_user_session', table_name='device_tokens', schema=SCHEMA)
    op.drop_column('device_tokens', 'session_id', schema=SCHEMA)
