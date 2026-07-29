"""rename facebook_page_id to instagram_user_id

Revision ID: c47e1f3a9d02
Revises: 862524f3344c
Create Date: 2026-07-29 00:05:00.000000

Instagram Login migration: under Facebook Login for Business, Meta's
webhook `entry[].id` really was a Facebook Page id. Instagram Login's
webhook payload carries the Instagram-scoped account id directly in that
same field, so the column is renamed (not dropped — the data shape and
role are unchanged, only what the id actually identifies) to stop the
column name from actively lying about its contents.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'c47e1f3a9d02'
down_revision: Union[str, None] = '862524f3344c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        'events', 'facebook_page_id', new_column_name='instagram_user_id', schema='webhook'
    )
    op.execute(
        "ALTER INDEX webhook.ix_webhook_events_facebook_page_id "
        "RENAME TO ix_webhook_events_instagram_user_id"
    )


def downgrade() -> None:
    op.execute(
        "ALTER INDEX webhook.ix_webhook_events_instagram_user_id "
        "RENAME TO ix_webhook_events_facebook_page_id"
    )
    op.alter_column(
        'events', 'instagram_user_id', new_column_name='facebook_page_id', schema='webhook'
    )
