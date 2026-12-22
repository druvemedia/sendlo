"""gmb event outbox (Unified Notifications Phase 1)

Additive only: one new table, `gmb.gmb_event_outbox`. No existing table changes, no backfill.

The new code writes a row here in the same transaction as a reply confirmed on Google or a
scheduled post reaching a terminal state; `gmb-event-publisher` publishes the rows. Old code
never reads the table, so running this migration before the new code is safe, and the new code
must not run before it (the reply/post transactions would fail on the missing table).

Downgrade drops the table. Rows still PENDING would never be published; drain them first
(`gmb-event-publisher` running, PENDING count 0) if the events matter.

Revision ID: e3f7a9c1b5d2
Revises: d7b4e2f9a1c6
Create Date: 2026-12-22 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'e3f7a9c1b5d2'
down_revision: Union[str, None] = 'd7b4e2f9a1c6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        'gmb_event_outbox',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('event_name', sa.String(100), nullable=False),
        sa.Column('payload', postgresql.JSONB(), nullable=False),
        sa.Column('user_id', sa.String(36), nullable=True),
        sa.Column('status', sa.String(16), nullable=False, server_default='PENDING'),
        sa.Column('publish_attempts', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('next_retry_at', _TS, nullable=True),
        sa.Column('published_at', _TS, nullable=True),
        sa.Column('created_at', _TS, nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', _TS, nullable=False, server_default=sa.text('now()')),
        schema='gmb',
    )
    op.create_index('ix_gmb_event_outbox_pending', 'gmb_event_outbox', ['created_at'], schema='gmb',
                    postgresql_where=sa.text("status = 'PENDING'"))
    op.create_index('ix_gmb_event_outbox_published_at', 'gmb_event_outbox', ['published_at'], schema='gmb',
                    postgresql_where=sa.text("status = 'PUBLISHED'"))
    op.create_index('ix_gmb_event_outbox_user_id', 'gmb_event_outbox', ['user_id'], schema='gmb')


def downgrade() -> None:
    op.drop_index('ix_gmb_event_outbox_user_id', table_name='gmb_event_outbox', schema='gmb')
    op.drop_index('ix_gmb_event_outbox_published_at', table_name='gmb_event_outbox', schema='gmb')
    op.drop_index('ix_gmb_event_outbox_pending', table_name='gmb_event_outbox', schema='gmb')
    op.drop_table('gmb_event_outbox', schema='gmb')
