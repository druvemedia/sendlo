"""init

Revision ID: c4a1f9d2e6b8
Revises:
Create Date: 2026-08-28 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c4a1f9d2e6b8'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Portable if run against a bare Postgres that never ran
    # infra/postgres/init-schemas.sql.
    op.execute("CREATE SCHEMA IF NOT EXISTS whatsapp")

    op.create_table(
        'whatsapp_accounts',
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('waba_id', sa.String(length=255), nullable=False),
        sa.Column('phone_number_id', sa.String(length=255), nullable=False),
        sa.Column('display_phone_number', sa.String(length=64), nullable=True),
        sa.Column('verified_name', sa.String(length=255), nullable=True),
        sa.Column('access_token', sa.Text(), nullable=False),
        sa.Column('connected', sa.Boolean(), server_default='true', nullable=False),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('phone_number_id'),
        schema='whatsapp',
    )
    op.create_index('ix_whatsapp_accounts_user_id_connected', 'whatsapp_accounts', ['user_id', 'connected'], unique=False, schema='whatsapp')
    op.create_index(op.f('ix_whatsapp_whatsapp_accounts_user_id'), 'whatsapp_accounts', ['user_id'], unique=False, schema='whatsapp')
    op.create_index(op.f('ix_whatsapp_whatsapp_accounts_waba_id'), 'whatsapp_accounts', ['waba_id'], unique=False, schema='whatsapp')


def downgrade() -> None:
    op.drop_index(op.f('ix_whatsapp_whatsapp_accounts_waba_id'), table_name='whatsapp_accounts', schema='whatsapp')
    op.drop_index(op.f('ix_whatsapp_whatsapp_accounts_user_id'), table_name='whatsapp_accounts', schema='whatsapp')
    op.drop_index('ix_whatsapp_accounts_user_id_connected', table_name='whatsapp_accounts', schema='whatsapp')
    op.drop_table('whatsapp_accounts', schema='whatsapp')
