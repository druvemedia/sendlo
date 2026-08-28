"""conversations

Revision ID: d8b2e4f7a1c6
Revises: c4a1f9d2e6b8
Create Date: 2026-08-29 00:00:00.000000

Adds `whatsapp.conversations` and `whatsapp.conversation_messages` — the
smallest additive schema for Phase 1B's inbound-only vertical slice. Field
names (`direction`, `occurred_at`) intentionally match the documented,
unbuilt cross-channel `CONVERSATION`/`CONVERSATION_MESSAGE` ER shape (see
docs/architecture/03-data-architecture.md) so a future migration into it is
additive, not a rewrite. No delivery/read-status columns — out of scope
for this phase.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'd8b2e4f7a1c6'
down_revision: Union[str, None] = 'c4a1f9d2e6b8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'conversations',
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('whatsapp_account_id', sa.UUID(), nullable=False),
        sa.Column('contact_wa_id', sa.String(length=32), nullable=False),
        sa.Column('contact_name', sa.String(length=255), nullable=True),
        sa.Column('last_message_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['whatsapp_account_id'], ['whatsapp.whatsapp_accounts.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('whatsapp_account_id', 'contact_wa_id', name='uq_conversations_account_contact'),
        schema='whatsapp',
    )
    op.create_index(op.f('ix_whatsapp_conversations_user_id'), 'conversations', ['user_id'], unique=False, schema='whatsapp')
    op.create_index(op.f('ix_whatsapp_conversations_whatsapp_account_id'), 'conversations', ['whatsapp_account_id'], unique=False, schema='whatsapp')

    op.create_table(
        'conversation_messages',
        sa.Column('conversation_id', sa.UUID(), nullable=False),
        sa.Column(
            'direction',
            sa.Enum('INBOUND', 'OUTBOUND', name='message_direction_enum', schema='whatsapp'),
            nullable=False,
        ),
        sa.Column('wa_message_id', sa.String(length=255), nullable=False),
        sa.Column('message_type', sa.String(length=50), nullable=False),
        sa.Column('text_body', sa.Text(), nullable=True),
        sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['conversation_id'], ['whatsapp.conversations.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('wa_message_id'),
        schema='whatsapp',
    )
    op.create_index(op.f('ix_whatsapp_conversation_messages_conversation_id'), 'conversation_messages', ['conversation_id'], unique=False, schema='whatsapp')


def downgrade() -> None:
    op.drop_index(op.f('ix_whatsapp_conversation_messages_conversation_id'), table_name='conversation_messages', schema='whatsapp')
    op.drop_table('conversation_messages', schema='whatsapp')
    sa.Enum(name="message_direction_enum", schema="whatsapp").drop(op.get_bind(), checkfirst=True)
    op.drop_index(op.f('ix_whatsapp_conversations_whatsapp_account_id'), table_name='conversations', schema='whatsapp')
    op.drop_index(op.f('ix_whatsapp_conversations_user_id'), table_name='conversations', schema='whatsapp')
    op.drop_table('conversations', schema='whatsapp')
