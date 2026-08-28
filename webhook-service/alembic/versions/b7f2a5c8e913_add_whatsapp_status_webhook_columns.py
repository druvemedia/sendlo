"""add whatsapp status webhook columns

Revision ID: b7f2a5c8e913
Revises: a4d8e6c2f913
Create Date: 2026-08-30 00:00:00.000000

Adds the WhatsApp delivery/read-status pipeline's own columns to
`webhook.events` (`whatsapp_status`, `whatsapp_status_timestamp`,
`whatsapp_failed_reason`) — Phase 1C. Reuses `whatsapp_message_id`/
`whatsapp_phone_number_id` (added in the
prior migration) for "which message, which number"; only the status value
and its own timestamp are new. The natural-key uniqueness for a status
event is `(wa_message_id, status)`, not `wa_message_id` alone (the same
message legitimately produces several status rows over its lifetime), so
this gets its own conditional unique index rather than reusing
`ux_events_whatsapp_message_id`.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b7f2a5c8e913'
down_revision: Union[str, None] = 'a4d8e6c2f913'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('events', sa.Column('whatsapp_status', sa.String(length=20), nullable=True), schema='webhook')
    op.add_column('events', sa.Column('whatsapp_status_timestamp', sa.DateTime(timezone=True), nullable=True), schema='webhook')
    op.add_column('events', sa.Column('whatsapp_failed_reason', sa.Text(), nullable=True), schema='webhook')
    op.create_index(
        'ux_events_whatsapp_status',
        'events',
        ['whatsapp_message_id', 'whatsapp_status'],
        unique=True,
        schema='webhook',
        postgresql_where=sa.text("meta_field = 'whatsapp_statuses'"),
    )


def downgrade() -> None:
    op.drop_index('ux_events_whatsapp_status', table_name='events', schema='webhook')
    op.drop_column('events', 'whatsapp_failed_reason', schema='webhook')
    op.drop_column('events', 'whatsapp_status_timestamp', schema='webhook')
    op.drop_column('events', 'whatsapp_status', schema='webhook')
