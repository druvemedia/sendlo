"""WhatsApp connection health and admin send limits (WA-3)

Additive: new columns with defaults on `whatsapp_accounts`, one new table. Code from before this revision ignores both.
Existing accounts start as UNKNOWN ("not checked"), not as an error.

Revision ID: a9b4d7e2c6f1
Revises: f6a2c4d8b7e3
Create Date: 2026-12-23 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'a9b4d7e2c6f1'
down_revision: Union[str, None] = 'f6a2c4d8b7e3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = (
    sa.Column('auth_status', sa.String(length=32), server_default='UNKNOWN', nullable=False),
    sa.Column('subscription_status', sa.String(length=32), server_default='UNKNOWN', nullable=False),
    sa.Column('health_error_code', sa.Integer(), nullable=True),
    sa.Column('health_checked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('health_next_check_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('health_failures', sa.Integer(), server_default='0', nullable=False),
    sa.Column('connected_at', sa.DateTime(timezone=True), nullable=True),
)


def upgrade() -> None:
    for column in _COLUMNS:
        op.add_column('whatsapp_accounts', column.copy(), schema='whatsapp')
    op.create_table(
        'send_limit_settings',
        sa.Column('id', sa.SmallInteger(), autoincrement=False, nullable=False),
        sa.Column('per_conversation_per_minute', sa.Integer(), nullable=True),
        sa.Column('per_user_per_minute', sa.Integer(), nullable=True),
        sa.Column('per_number_per_day', sa.Integer(), nullable=True),
        sa.Column('updated_by', sa.String(length=64), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('id = 1', name='ck_send_limit_settings_single_row'),
        sa.PrimaryKeyConstraint('id'),
        schema='whatsapp',
    )


def downgrade() -> None:
    op.drop_table('send_limit_settings', schema='whatsapp')
    for column in reversed(_COLUMNS):
        op.drop_column('whatsapp_accounts', column.name, schema='whatsapp')
