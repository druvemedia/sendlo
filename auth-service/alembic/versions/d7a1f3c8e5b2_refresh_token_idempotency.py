"""refresh token idempotency (latest rotation, stale-rotation guard)

Revision ID: d7a1f3c8e5b2
Revises: b9e2d7c4a1f8
Create Date: 2026-12-26 00:00:00.000000

Additive: four nullable columns on `auth.sessions` that describe the latest
refresh-token rotation (hashes and JWT claims, never a token or a key), and a
trigger. No backfill: they are filled by the next rotation.

The trigger refuses a new `refresh_token_hash` unless `refresh_count` is the
stored value plus one. Every version of auth-service writes "the count I read,
plus one" with a new hash, so a writer that read the row before another rotation
committed is refused, whichever version it runs. Without it an older instance,
which takes no row lock, would overwrite the newer rotation and both callers
would hold a "valid" token. An UPDATE that had to wait for the row lock is
checked against the row as committed by then, not as the statement first saw it.

Run before the new auth-service code starts: that code selects the new columns in
every session query. The previous code keeps working on this schema, so a code
rollback leaves the migration in place. Downgrade only after the old code is
back; it loses nothing but the ability to repeat the latest refresh.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = 'd7a1f3c8e5b2'
down_revision: Union[str, None] = 'b9e2d7c4a1f8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The table is on the refresh path. Give up instead of queueing behind a long
# transaction, where every session query would then wait behind the migration.
LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"

CREATE_FUNCTION = """
CREATE FUNCTION auth.sessions_refuse_stale_rotation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'stale refresh token rotation refused'
        USING ERRCODE = 'serialization_failure';
END;
$$
"""

CREATE_TRIGGER = """
CREATE TRIGGER sessions_refuse_stale_rotation
BEFORE UPDATE ON auth.sessions
FOR EACH ROW
WHEN (
    NEW.refresh_token_hash IS DISTINCT FROM OLD.refresh_token_hash
    AND NEW.refresh_count IS DISTINCT FROM OLD.refresh_count + 1
)
EXECUTE FUNCTION auth.sessions_refuse_stale_rotation()
"""


def upgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.add_column('sessions', sa.Column('rotated_from_hash', sa.String(length=64), nullable=True), schema='auth')
    op.add_column('sessions', sa.Column('rotation_operation_hash', sa.String(length=64), nullable=True), schema='auth')
    op.add_column('sessions', sa.Column('rotation_token_jti', postgresql.UUID(as_uuid=True), nullable=True), schema='auth')
    op.add_column('sessions', sa.Column('rotation_issued_at', sa.DateTime(timezone=True), nullable=True), schema='auth')
    op.execute(CREATE_FUNCTION)
    op.execute(CREATE_TRIGGER)


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.execute("DROP TRIGGER sessions_refuse_stale_rotation ON auth.sessions")
    op.execute("DROP FUNCTION auth.sessions_refuse_stale_rotation()")
    op.drop_column('sessions', 'rotation_issued_at', schema='auth')
    op.drop_column('sessions', 'rotation_token_jti', schema='auth')
    op.drop_column('sessions', 'rotation_operation_hash', schema='auth')
    op.drop_column('sessions', 'rotated_from_hash', schema='auth')
