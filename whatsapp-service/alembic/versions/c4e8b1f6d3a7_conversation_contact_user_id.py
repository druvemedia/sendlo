"""Identify a conversation's customer by Meta's user id (WA5-1a)

WhatsApp can deliver a message without the customer's phone number, but always with a business-scoped user id.

No row is changed, merged or deleted. Existing conversations keep their phone number and get the user id with the
customer's next message. The new rule "at least one identifier" exempts rows from before this migration: they may have
an empty `contact_wa_id`, and PostgreSQL checks a constraint, even a NOT VALID one, on every later update of a row, for
example when the conversation is marked as read.

Revision ID: c4e8b1f6d3a7
Revises: a9b4d7e2c6f1
Create Date: 2026-12-24 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'c4e8b1f6d3a7'
down_revision: Union[str, None] = 'a9b4d7e2c6f1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Give up rather than let messages queue behind this migration.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column('conversations', sa.Column('contact_user_id', sa.String(length=255), nullable=True), schema='whatsapp')
    op.add_column('conversations', sa.Column('contact_username', sa.String(length=255), nullable=True), schema='whatsapp')
    op.alter_column(
        'conversations', 'contact_wa_id', existing_type=sa.String(length=32), nullable=True, schema='whatsapp'
    )
    op.create_index(
        'uq_conversations_account_contact_user_id',
        'conversations',
        ['whatsapp_account_id', 'contact_user_id'],
        unique=True,
        schema='whatsapp',
        postgresql_where=sa.text('contact_user_id IS NOT NULL'),
    )
    op.create_index(
        'uq_conversations_account_phone_only_contact',
        'conversations',
        ['whatsapp_account_id', 'contact_wa_id'],
        unique=True,
        schema='whatsapp',
        postgresql_where=sa.text('contact_user_id IS NULL'),
    )
    op.drop_constraint('uq_conversations_account_contact', 'conversations', schema='whatsapp', type_='unique')
    # The table is locked by now, so every row that exists is older than clock_timestamp().
    op.execute(
        """
        DO $$
        BEGIN
            EXECUTE format(
                'ALTER TABLE whatsapp.conversations ADD CONSTRAINT ck_conversations_contact_identity CHECK ('
                'COALESCE(contact_user_id, '''') <> '''' OR COALESCE(contact_wa_id, '''') <> '''' '
                'OR created_at < %L::timestamptz)',
                clock_timestamp()
            );
        END $$
        """
    )


def downgrade() -> None:
    """Forgets the user ids. Refuses if a conversation can't exist under the old rules, instead of deleting it."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("LOCK TABLE whatsapp.conversations IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM whatsapp.conversations WHERE contact_wa_id IS NULL)
                OR EXISTS (
                    SELECT 1 FROM whatsapp.conversations
                    GROUP BY whatsapp_account_id, contact_wa_id HAVING count(*) > 1
                )
            THEN
                RAISE EXCEPTION 'cannot downgrade: some conversations have no phone number or share one';
            END IF;
        END $$
        """
    )
    op.drop_constraint('ck_conversations_contact_identity', 'conversations', schema='whatsapp', type_='check')
    op.create_unique_constraint(
        'uq_conversations_account_contact', 'conversations', ['whatsapp_account_id', 'contact_wa_id'], schema='whatsapp'
    )
    op.drop_index('uq_conversations_account_phone_only_contact', table_name='conversations', schema='whatsapp')
    op.drop_index('uq_conversations_account_contact_user_id', table_name='conversations', schema='whatsapp')
    op.alter_column(
        'conversations', 'contact_wa_id', existing_type=sa.String(length=32), nullable=False, schema='whatsapp'
    )
    op.drop_column('conversations', 'contact_username', schema='whatsapp')
    op.drop_column('conversations', 'contact_user_id', schema='whatsapp')
