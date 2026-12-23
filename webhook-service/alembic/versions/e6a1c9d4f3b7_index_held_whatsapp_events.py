"""index held WhatsApp events without blocking webhooks (WA-3)

CONCURRENTLY, so Instagram and WhatsApp webhooks are stored while it builds. It can't run inside a transaction:
`autocommit_block` first commits the revisions before this one, which also releases their lock on webhook.events.

If the build is interrupted PostgreSQL leaves an INVALID index behind. Running the upgrade again removes it first.

Revision ID: e6a1c9d4f3b7
Revises: d4e9b7f2a6c8
Create Date: 2026-12-23 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'e6a1c9d4f3b7'
down_revision: Union[str, None] = 'd4e9b7f2a6c8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NAME = 'ix_events_held_for_account_id'


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(_NAME, table_name='events', schema='webhook', postgresql_concurrently=True, if_exists=True)
        op.create_index(
            _NAME, 'events', ['held_for_account_id'], schema='webhook', postgresql_concurrently=True,
            postgresql_where=sa.text('held_for_account_id IS NOT NULL'),
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(_NAME, table_name='events', schema='webhook', postgresql_concurrently=True, if_exists=True)
