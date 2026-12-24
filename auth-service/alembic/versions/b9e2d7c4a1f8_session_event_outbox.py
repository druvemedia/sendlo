"""session event outbox (M-A Phase 2, durable revocation events)

Revision ID: b9e2d7c4a1f8
Revises: a6d3f9b2c8e4
Create Date: 2026-12-24 00:00:00.000000

Additive only: `auth.session_event_outbox`. While SESSION_REVOCATION_EVENTS_ENABLED
is on, every session revocation inserts its event here in the same transaction,
and `auth-session-event-publisher` publishes it (deleting the row once the broker
has accepted and routed it). No foreign key: a purged user's last event must
still go out. No existing table or column changes.

Downgrade drops the table, and only an empty one: while any row is left
(PENDING or FAILED, i.e. an event that was never published) it raises and
changes nothing, so no revocation event is ever dropped by a rollback. Turn
SESSION_REVOCATION_EVENTS_ENABLED off, let auth-session-event-publisher drain
the table, resolve FAILED rows (docs/operations/runbook.md), then downgrade.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = 'b9e2d7c4a1f8'
down_revision: Union[str, None] = 'a6d3f9b2c8e4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'session_event_outbox',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('seq', sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column('event_id', sa.String(length=64), nullable=False),
        sa.Column('event_name', sa.String(length=100), nullable=False),
        sa.Column('payload', postgresql.JSONB(), nullable=False),
        sa.Column('status', sa.String(length=16), server_default='PENDING', nullable=False),
        sa.Column('publish_attempts', sa.Integer(), server_default='0', nullable=False),
        sa.Column('last_error', sa.String(length=200), nullable=True),
        sa.Column('next_retry_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        schema='auth',
    )
    op.create_index(
        'ix_session_event_outbox_pending', 'session_event_outbox', ['seq'], schema='auth',
        postgresql_where=sa.text("status = 'PENDING'"),
    )


# Runs inside the migration's transaction (also in `--sql` mode): RAISE aborts it before anything is dropped.
REFUSE_UNLESS_EMPTY = """
DO $$
DECLARE
    pending bigint;
    failed bigint;
BEGIN
    SELECT count(*) FILTER (WHERE status = 'PENDING'), count(*) FILTER (WHERE status <> 'PENDING')
      INTO pending, failed
      FROM auth.session_event_outbox;
    IF pending + failed > 0 THEN
        RAISE EXCEPTION 'refusing to downgrade b9e2d7c4a1f8, auth.session_event_outbox still holds % pending and % failed session event(s) that were never published', pending, failed
            USING HINT = 'Turn SESSION_REVOCATION_EVENTS_ENABLED off, keep auth-session-event-publisher running until the table is empty, resolve FAILED rows (docs/operations/runbook.md), then downgrade again. Nothing was dropped.';
    END IF;
END
$$;
"""


def downgrade() -> None:
    op.execute(REFUSE_UNLESS_EMPTY)
    op.drop_index('ix_session_event_outbox_pending', table_name='session_event_outbox', schema='auth')
    op.drop_table('session_event_outbox', schema='auth')
