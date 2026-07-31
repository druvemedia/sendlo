"""add postback webhook columns

Revision ID: f7c3a9e2b615
Revises: e3a7c2f91d84
Create Date: 2026-07-31 00:00:00.000000

Adds the postback pipeline's own columns to `webhook.events`
(`postback_mid`, `postback_title`, `postback_payload`) — a structurally
separate payload shape from both comments and messages (`messaging[].postback`
vs `messaging[].message`), so these get their own columns rather than
reusing the message-named ones. `postback_mid` gets the same conditional
(non-null) unique index as `comment_id`/`meta_message_id`.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'f7c3a9e2b615'
down_revision: Union[str, None] = 'e3a7c2f91d84'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('events', sa.Column('postback_mid', sa.String(length=255), nullable=True), schema='webhook')
    op.add_column('events', sa.Column('postback_title', sa.Text(), nullable=True), schema='webhook')
    op.add_column('events', sa.Column('postback_payload', sa.Text(), nullable=True), schema='webhook')
    op.create_index(
        'ux_events_postback_mid',
        'events',
        ['postback_mid'],
        unique=True,
        schema='webhook',
        postgresql_where=sa.text('postback_mid IS NOT NULL'),
    )


def downgrade() -> None:
    op.drop_index('ux_events_postback_mid', table_name='events', schema='webhook')
    op.drop_column('events', 'postback_payload', schema='webhook')
    op.drop_column('events', 'postback_title', schema='webhook')
    op.drop_column('events', 'postback_mid', schema='webhook')
