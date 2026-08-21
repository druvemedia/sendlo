"""init

Revision ID: 0081fdd5e141
Revises:
Create Date: 2026-08-21 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0081fdd5e141'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Portable if run against a bare Postgres that never ran
    # infra/postgres/init-schemas.sql.
    op.execute("CREATE SCHEMA IF NOT EXISTS gmb")

    op.create_table(
        'gmb_accounts',
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('google_user_id', sa.String(length=255), nullable=False),
        sa.Column('email', sa.String(length=255), nullable=True),
        sa.Column('access_token', sa.Text(), nullable=False),
        sa.Column('refresh_token', sa.Text(), nullable=True),
        sa.Column('token_expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('scope', sa.String(length=512), nullable=True),
        sa.Column('last_refreshed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('connected', sa.Boolean(), server_default='true', nullable=False),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('google_user_id'),
        schema='gmb',
    )
    op.create_index('ix_gmb_accounts_user_id_connected', 'gmb_accounts', ['user_id', 'connected'], unique=False, schema='gmb')
    op.create_index(op.f('ix_gmb_gmb_accounts_user_id'), 'gmb_accounts', ['user_id'], unique=False, schema='gmb')

    op.create_table(
        'oauth_states',
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('state', sa.String(length=64), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('platform', sa.String(length=16), nullable=False),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('state'),
        schema='gmb',
    )
    op.create_index(op.f('ix_gmb_oauth_states_state'), 'oauth_states', ['state'], unique=False, schema='gmb')
    op.create_index(op.f('ix_gmb_oauth_states_user_id'), 'oauth_states', ['user_id'], unique=False, schema='gmb')

    op.create_table(
        'gmb_locations',
        sa.Column('gmb_account_id', sa.UUID(), nullable=False),
        sa.Column('google_account_resource', sa.String(length=255), nullable=False),
        sa.Column('google_location_resource', sa.String(length=255), nullable=False),
        sa.Column('display_name', sa.String(length=255), nullable=True),
        sa.Column('address', sa.String(length=1024), nullable=True),
        sa.Column('is_verified', sa.Boolean(), nullable=True),
        sa.Column('enabled', sa.Boolean(), server_default='false', nullable=False),
        sa.Column('last_synced_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['gmb_account_id'], ['gmb.gmb_accounts.id']),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )
    op.create_index(
        'ix_gmb_locations_account_resource', 'gmb_locations',
        ['gmb_account_id', 'google_location_resource'], unique=True, schema='gmb',
    )
    op.create_index(op.f('ix_gmb_gmb_locations_gmb_account_id'), 'gmb_locations', ['gmb_account_id'], unique=False, schema='gmb')

    op.create_table(
        'gmb_business_context',
        sa.Column('gmb_location_id', sa.UUID(), nullable=False),
        sa.Column('business_name', sa.String(length=255), nullable=True),
        sa.Column('category', sa.String(length=255), nullable=True),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('brand_tone', sa.String(length=255), nullable=True),
        sa.Column('language', sa.String(length=16), server_default='en', nullable=False),
        sa.Column('brand_instructions', sa.Text(), nullable=True),
        sa.Column('forbidden_topics', sa.ARRAY(sa.String(length=255)), nullable=True),
        sa.Column('preferred_phrases', sa.ARRAY(sa.String(length=255)), nullable=True),
        sa.Column('sign_off', sa.String(length=255), nullable=True),
        sa.Column('escalation_contact', sa.String(length=255), nullable=True),
        sa.Column('created_by_admin_id', sa.UUID(), nullable=True),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('gmb_location_id'),
        schema='gmb',
    )

    op.create_table(
        'gmb_automation_settings',
        sa.Column('gmb_location_id', sa.UUID(), nullable=False),
        sa.Column(
            'status',
            sa.Enum('AUTOMATION_ENABLED', 'AUTOMATION_DISABLED', name='automation_status_enum', schema='gmb'),
            server_default='AUTOMATION_ENABLED', nullable=False,
        ),
        sa.Column('auto_reply_min_rating', sa.SmallInteger(), server_default='3', nullable=False),
        sa.Column('auto_reply_max_rating', sa.SmallInteger(), server_default='5', nullable=False),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('gmb_location_id'),
        schema='gmb',
    )


def downgrade() -> None:
    op.drop_table('gmb_automation_settings', schema='gmb')
    op.drop_table('gmb_business_context', schema='gmb')
    op.drop_index('ix_gmb_gmb_locations_gmb_account_id', table_name='gmb_locations', schema='gmb')
    op.drop_index('ix_gmb_locations_account_resource', table_name='gmb_locations', schema='gmb')
    op.drop_table('gmb_locations', schema='gmb')
    op.drop_index(op.f('ix_gmb_oauth_states_user_id'), table_name='oauth_states', schema='gmb')
    op.drop_index(op.f('ix_gmb_oauth_states_state'), table_name='oauth_states', schema='gmb')
    op.drop_table('oauth_states', schema='gmb')
    op.drop_index(op.f('ix_gmb_gmb_accounts_user_id'), table_name='gmb_accounts', schema='gmb')
    op.drop_index('ix_gmb_accounts_user_id_connected', table_name='gmb_accounts', schema='gmb')
    op.drop_table('gmb_accounts', schema='gmb')
    # DROP TABLE does not drop the native enum type it used — without this,
    # re-running upgrade() after a downgrade fails with "type already exists".
    sa.Enum(name="automation_status_enum", schema="gmb").drop(op.get_bind(), checkfirst=True)
