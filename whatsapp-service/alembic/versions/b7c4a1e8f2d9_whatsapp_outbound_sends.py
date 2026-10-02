"""whatsapp outbound sends

Revision ID: b7c4a1e8f2d9
Revises: a2f8c1e6b9d4
Create Date: 2026-09-30 00:00:00.000000

H3-1 — schema/state foundation ONLY. Adds `whatsapp.whatsapp_outbound_sends`,
the durable outbox row for one logical outbound-send attempt (see
`app/models/whatsapp_outbound_send.py`'s module docstring for the full
reasoning). Purely additive: a new table and a new enum
(`outbound_send_status_enum`), no change to any existing table, enum,
event, or queue. No repository, worker, or `send_reply` change accompanies
this migration — nothing reads or writes this table yet.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b7c4a1e8f2d9'
down_revision: Union[str, None] = 'a2f8c1e6b9d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # A brand-new enum, referenced only by this migration's own
    # `op.create_table` call — `op.create_table` auto-emits `CREATE TYPE`
    # for a new enum column on a brand-new table (same as
    # `message_direction_enum` in the original `d8b2e4f7a1c6` migration),
    # unlike `op.add_column` against an existing table (see `e6c3a9f1b7d4`'s
    # own comment for why that case needs an explicit `.create()` call).
    op.create_table(
        'whatsapp_outbound_sends',
        sa.Column('conversation_id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('idempotency_key', sa.String(length=255), nullable=False),
        sa.Column('text_body', sa.Text(), nullable=False),
        sa.Column(
            'status',
            sa.Enum(
                'QUEUED', 'SENDING', 'SENT', 'FAILED', 'UNKNOWN',
                name='outbound_send_status_enum', schema='whatsapp',
            ),
            server_default='QUEUED', nullable=False,
        ),
        sa.Column('wa_message_id', sa.String(length=255), nullable=True),
        sa.Column('conversation_message_id', sa.UUID(), nullable=True),
        sa.Column('attempt_count', sa.Integer(), server_default='0', nullable=False),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('next_retry_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('claimed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['conversation_id'], ['whatsapp.conversations.id']),
        sa.ForeignKeyConstraint(['conversation_message_id'], ['whatsapp.conversation_messages.id']),
        sa.PrimaryKeyConstraint('id'),
        # The idempotency authority (see model docstring) — durable
        # replacement for Redis's `whatsapp_send:lock:*` key as the source
        # of truth for "has this logical send already been attempted".
        sa.UniqueConstraint(
            'user_id', 'idempotency_key', name='uq_whatsapp_outbound_sends_user_idempotency_key'
        ),
        schema='whatsapp',
    )
    op.create_index(
        op.f('ix_whatsapp_whatsapp_outbound_sends_conversation_id'),
        'whatsapp_outbound_sends',
        ['conversation_id'],
        unique=False,
        schema='whatsapp',
    )
    # Partial unique index — `wa_message_id` is nullable (unlike
    # `ConversationMessage.wa_message_id`), so this explicitly guarantees
    # "at most one row per KNOWN wamid" without every QUEUED/SENDING row
    # needing a placeholder value. Same conditional-uniqueness pattern as
    # `webhook.events`' four partial indexes and this same service's own
    # `ux_events_whatsapp_message_id`-style constraints.
    op.create_index(
        'uq_whatsapp_outbound_sends_wa_message_id',
        'whatsapp_outbound_sends',
        ['wa_message_id'],
        unique=True,
        schema='whatsapp',
        postgresql_where=sa.text('wa_message_id IS NOT NULL'),
    )
    # The eventual worker's polling query (H3-3+, not implemented in this
    # phase): "give me QUEUED rows whose retry backoff has elapsed" — same
    # shape as `Event.list_due`'s `ix_events_processing_status` and
    # instagram-service's `MessageDelivery.list_due`'s `ix_message_deliveries_status`.
    op.create_index(
        'ix_whatsapp_outbound_sends_status_next_retry_at',
        'whatsapp_outbound_sends',
        ['status', 'next_retry_at'],
        unique=False,
        schema='whatsapp',
    )


def downgrade() -> None:
    op.drop_index(
        'ix_whatsapp_outbound_sends_status_next_retry_at',
        table_name='whatsapp_outbound_sends',
        schema='whatsapp',
    )
    op.drop_index(
        'uq_whatsapp_outbound_sends_wa_message_id',
        table_name='whatsapp_outbound_sends',
        schema='whatsapp',
    )
    op.drop_index(
        op.f('ix_whatsapp_whatsapp_outbound_sends_conversation_id'),
        table_name='whatsapp_outbound_sends',
        schema='whatsapp',
    )
    op.drop_table('whatsapp_outbound_sends', schema='whatsapp')
    sa.Enum(name='outbound_send_status_enum', schema='whatsapp').drop(op.get_bind(), checkfirst=True)
