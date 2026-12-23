"""hold WhatsApp events received while the number is disconnected (WA-3)

Additive: one enum value, one nullable column, one index. Code from before this revision never selects HELD rows, so
after a rollback of the code they simply wait.

Revision ID: c3d8a6f1e2b7
Revises: b7f2a5c8e913
Create Date: 2026-12-23 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = 'c3d8a6f1e2b7'
down_revision: Union[str, None] = 'b7f2a5c8e913'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TYPE webhook.processing_status_enum ADD VALUE IF NOT EXISTS 'HELD'")
    op.add_column('events', sa.Column('held_for_account_id', postgresql.UUID(as_uuid=True), nullable=True), schema='webhook')
    op.create_index(
        'ix_events_held_for_account_id',
        'events',
        ['held_for_account_id'],
        schema='webhook',
        postgresql_where=sa.text('held_for_account_id IS NOT NULL'),
    )


def downgrade() -> None:
    # Held messages become FAILED ones, which the requeue route can still deliver. PostgreSQL can't drop an enum
    # value; an unused one is harmless and `upgrade` accepts it.
    op.execute(
        "UPDATE webhook.events SET processing_status = 'FAILED', last_error = '(account disconnected)' "
        "WHERE processing_status = 'HELD'"
    )
    op.drop_index('ix_events_held_for_account_id', table_name='events', schema='webhook')
    op.drop_column('events', 'held_for_account_id', schema='webhook')
