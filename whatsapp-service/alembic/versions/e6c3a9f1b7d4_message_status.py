"""message status

Revision ID: e6c3a9f1b7d4
Revises: d8b2e4f7a1c6
Create Date: 2026-08-30 00:00:00.000000

Adds outbound delivery-status tracking to `whatsapp.conversation_messages`
(`status`, `sent_at`, `delivered_at`, `read_at`, `failed_reason`) — Phase 1C.
All nullable/additive; only ever populated on `direction=OUTBOUND` rows.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e6c3a9f1b7d4'
down_revision: Union[str, None] = 'd8b2e4f7a1c6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Unlike `op.create_table` (which auto-emits `CREATE TYPE` for an enum
    # column on a brand-new table), `op.add_column` against an EXISTING
    # table does not — the type must be created explicitly first, or the
    # subsequent `ALTER TABLE ADD COLUMN` fails with "type does not exist".
    status_enum = sa.Enum('SENT', 'DELIVERED', 'READ', 'FAILED', name='message_status_enum', schema='whatsapp')
    status_enum.create(op.get_bind(), checkfirst=True)
    op.add_column('conversation_messages', sa.Column('status', status_enum, nullable=True), schema='whatsapp')
    op.add_column('conversation_messages', sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True), schema='whatsapp')
    op.add_column('conversation_messages', sa.Column('delivered_at', sa.DateTime(timezone=True), nullable=True), schema='whatsapp')
    op.add_column('conversation_messages', sa.Column('read_at', sa.DateTime(timezone=True), nullable=True), schema='whatsapp')
    op.add_column('conversation_messages', sa.Column('failed_reason', sa.Text(), nullable=True), schema='whatsapp')


def downgrade() -> None:
    op.drop_column('conversation_messages', 'failed_reason', schema='whatsapp')
    op.drop_column('conversation_messages', 'read_at', schema='whatsapp')
    op.drop_column('conversation_messages', 'delivered_at', schema='whatsapp')
    op.drop_column('conversation_messages', 'sent_at', schema='whatsapp')
    op.drop_column('conversation_messages', 'status', schema='whatsapp')
    sa.Enum(name="message_status_enum", schema="whatsapp").drop(op.get_bind(), checkfirst=True)
