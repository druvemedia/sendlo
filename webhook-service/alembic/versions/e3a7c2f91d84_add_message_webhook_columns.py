"""add message webhook columns

Revision ID: e3a7c2f91d84
Revises: c47e1f3a9d02
Create Date: 2026-07-31 00:00:00.000000

Adds the messaging pipeline's own columns to `webhook.events`
(`sender_instagram_id`, `message_text`, `meta_message_id`) — a structurally
separate payload shape from comments (`entry[].messaging[]` vs
`entry[].changes[]`), so these get their own columns rather than reusing
the comment-named ones. `meta_message_id` gets the same conditional
(non-null) unique index as `comment_id`, for retry-dedup on Meta's natural
message id.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'e3a7c2f91d84'
down_revision: Union[str, None] = 'c47e1f3a9d02'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('events', sa.Column('sender_instagram_id', sa.String(length=255), nullable=True), schema='webhook')
    op.add_column('events', sa.Column('message_text', sa.Text(), nullable=True), schema='webhook')
    op.add_column('events', sa.Column('meta_message_id', sa.String(length=255), nullable=True), schema='webhook')
    op.create_index(
        'ux_events_meta_message_id',
        'events',
        ['meta_message_id'],
        unique=True,
        schema='webhook',
        postgresql_where=sa.text('meta_message_id IS NOT NULL'),
    )


def downgrade() -> None:
    op.drop_index('ux_events_meta_message_id', table_name='events', schema='webhook')
    op.drop_column('events', 'meta_message_id', schema='webhook')
    op.drop_column('events', 'message_text', schema='webhook')
    op.drop_column('events', 'sender_instagram_id', schema='webhook')
