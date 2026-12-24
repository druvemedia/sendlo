"""processed session events (M-A Phase 2, idempotent revocation handling)

Revision ID: a4f1c8e2d9b7
Revises: e7b2c4d9a1f6
Create Date: 2026-12-24 00:00:00.000000

Additive only: `notification.processed_session_events (event_id PK, event_name,
processed_at)`. The event consumer records each session-ending event it applied
in the same transaction as the device-token invalidation, and skips an event_id
it has already applied (a duplicate must not switch off a device that signed in
again in between). Pruned by the consumer after 30 days. No existing table changes.

Downgrade drops the table; the previous code does not read it.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a4f1c8e2d9b7"
down_revision: Union[str, None] = "e7b2c4d9a1f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "notification"


def upgrade() -> None:
    op.create_table(
        "processed_session_events",
        sa.Column("event_id", sa.String(length=64), primary_key=True),
        sa.Column("event_name", sa.String(length=100), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_processed_session_events_processed_at", "processed_session_events", ["processed_at"], schema=SCHEMA
    )


def downgrade() -> None:
    op.drop_index("ix_processed_session_events_processed_at", table_name="processed_session_events", schema=SCHEMA)
    op.drop_table("processed_session_events", schema=SCHEMA)
