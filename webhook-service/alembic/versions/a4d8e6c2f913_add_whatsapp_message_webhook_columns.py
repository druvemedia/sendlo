"""add whatsapp message webhook columns

Revision ID: a4d8e6c2f913
Revises: f7c3a9e2b615
Create Date: 2026-08-28 00:00:00.000000

Adds the WhatsApp inbound-message pipeline's own columns to
`webhook.events` (`whatsapp_phone_number_id`, `whatsapp_contact_wa_id`,
`whatsapp_contact_name`, `whatsapp_message_id`, `whatsapp_message_type`,
`whatsapp_message_text`, `whatsapp_message_timestamp`) — a structurally separate payload shape from every
Instagram pipeline (`entry[].changes[].value.messages[]` under
`field=="messages"`, not `entry[].messaging[]`), so these get their own
columns rather than reusing the Instagram-named ones. `whatsapp_message_id`
gets a conditional unique index scoped to `meta_field='whatsapp_messages'`
(not just "where not null") since a future status-event pipeline will
reuse this same column for a different natural-key shape (one wamid
recurring across several status rows).

Phase 1B, inbound text messages only — no delivery/read status columns
yet (Meta's `statuses[]` webhook shape is later-phase scope).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'a4d8e6c2f913'
down_revision: Union[str, None] = 'f7c3a9e2b615'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('events', sa.Column('whatsapp_phone_number_id', sa.String(length=255), nullable=True), schema='webhook')
    op.add_column('events', sa.Column('whatsapp_contact_wa_id', sa.String(length=64), nullable=True), schema='webhook')
    op.add_column('events', sa.Column('whatsapp_contact_name', sa.String(length=255), nullable=True), schema='webhook')
    op.add_column('events', sa.Column('whatsapp_message_id', sa.String(length=255), nullable=True), schema='webhook')
    op.add_column('events', sa.Column('whatsapp_message_type', sa.String(length=50), nullable=True), schema='webhook')
    op.add_column('events', sa.Column('whatsapp_message_text', sa.Text(), nullable=True), schema='webhook')
    op.add_column('events', sa.Column('whatsapp_message_timestamp', sa.DateTime(timezone=True), nullable=True), schema='webhook')
    op.create_index(
        op.f('ix_webhook_events_whatsapp_phone_number_id'), 'events', ['whatsapp_phone_number_id'],
        unique=False, schema='webhook',
    )
    op.create_index(
        'ux_events_whatsapp_message_id',
        'events',
        ['whatsapp_message_id'],
        unique=True,
        schema='webhook',
        postgresql_where=sa.text("meta_field = 'whatsapp_messages'"),
    )


def downgrade() -> None:
    op.drop_index('ux_events_whatsapp_message_id', table_name='events', schema='webhook')
    op.drop_index(op.f('ix_webhook_events_whatsapp_phone_number_id'), table_name='events', schema='webhook')
    op.drop_column('events', 'whatsapp_message_timestamp', schema='webhook')
    op.drop_column('events', 'whatsapp_message_text', schema='webhook')
    op.drop_column('events', 'whatsapp_message_type', schema='webhook')
    op.drop_column('events', 'whatsapp_message_id', schema='webhook')
    op.drop_column('events', 'whatsapp_contact_name', schema='webhook')
    op.drop_column('events', 'whatsapp_contact_wa_id', schema='webhook')
    op.drop_column('events', 'whatsapp_phone_number_id', schema='webhook')
