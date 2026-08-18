"""gate7 campaigns

Revision ID: c3d8f6a1b524
Revises: f4b8e1a7d395
Create Date: 2026-08-19 00:00:00.000000

Notification Platform project, Gate 7: two additive columns on the
already-existing `notification_campaigns` table (no new table — the model
has held everything else needed since Gate 1's scaffold):

1. `resolved_recipient_ids` (JSONB, nullable) — the audience snapshot
   admin-service resolves at commit-to-send time, frozen for audit/
   reproducibility rather than re-resolved live on every worker tick.
2. `next_batch_offset` (Integer, default 0) — the batch-fan-out worker's
   cursor into that snapshot.

Plus one index (`status`, `scheduled_for`) for the worker's own sweep
query, matching `ix_notification_deliveries_status_retry`'s existing
"index the poll query" discipline.

Test-driven audit finding: a campaign fanning out to PUSH collided on
`ux_notification_deliveries_campaign_dedup` (`campaign_id`, `channel`,
`recipient_user_id`) the same way an event-triggered PUSH send once
collided on the event-dedup index before Gate 5's own fix — a user's
SECOND device for the same campaign has the identical `(campaign_id,
'PUSH', recipient_user_id)` tuple as their first, so it was silently
treated as a duplicate insert and dropped. Fixed the same way Gate 5 fixed
it: narrow the existing index to exclude PUSH, add a PUSH-only equivalent
keyed on `device_token_id` instead of `recipient_user_id`.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c3d8f6a1b524"
down_revision: Union[str, None] = "f4b8e1a7d395"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "notification"


def upgrade() -> None:
    op.add_column(
        "notification_campaigns", sa.Column("resolved_recipient_ids", sa.dialects.postgresql.JSONB(), nullable=True),
        schema=SCHEMA,
    )
    op.add_column(
        "notification_campaigns",
        sa.Column("next_batch_offset", sa.Integer(), nullable=False, server_default="0"),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_notification_campaigns_status_scheduled_for", "notification_campaigns", ["status", "scheduled_for"],
        schema=SCHEMA,
    )

    op.drop_index("ux_notification_deliveries_campaign_dedup", table_name="notification_deliveries", schema=SCHEMA)
    op.create_index(
        "ux_notification_deliveries_campaign_dedup", "notification_deliveries",
        ["campaign_id", "channel", "recipient_user_id"],
        unique=True, schema=SCHEMA,
        postgresql_where=sa.text("campaign_id IS NOT NULL AND channel != 'PUSH'"),
    )
    op.create_index(
        "ux_notification_deliveries_campaign_push_device_dedup", "notification_deliveries",
        ["campaign_id", "notification_key", "device_token_id"],
        unique=True, schema=SCHEMA,
        postgresql_where=sa.text("campaign_id IS NOT NULL AND device_token_id IS NOT NULL AND channel = 'PUSH'"),
    )


def downgrade() -> None:
    op.drop_index(
        "ux_notification_deliveries_campaign_push_device_dedup", table_name="notification_deliveries", schema=SCHEMA
    )
    op.drop_index("ux_notification_deliveries_campaign_dedup", table_name="notification_deliveries", schema=SCHEMA)
    op.create_index(
        "ux_notification_deliveries_campaign_dedup", "notification_deliveries",
        ["campaign_id", "channel", "recipient_user_id"],
        unique=True, schema=SCHEMA, postgresql_where=sa.text("campaign_id IS NOT NULL"),
    )

    op.drop_index(
        "ix_notification_campaigns_status_scheduled_for", table_name="notification_campaigns", schema=SCHEMA
    )
    op.drop_column("notification_campaigns", "next_batch_offset", schema=SCHEMA)
    op.drop_column("notification_campaigns", "resolved_recipient_ids", schema=SCHEMA)
