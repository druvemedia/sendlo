"""whatsapp unmatched statuses

Revision ID: a2f8c1e6b9d4
Revises: f1a4d7c2b9e3
Create Date: 2026-09-28 00:00:00.000000

Adds `whatsapp.whatsapp_unmatched_statuses` (WA-1, H4) — a delivery/read/
failure status webhook parked because its `ConversationMessage` row didn't
exist yet when it was processed (a genuine race between the async status-
webhook pipeline and the synchronous send path). See
`app/models/whatsapp_unmatched_status.py`'s module docstring for the full
reasoning, and `ConversationMessageRepository` for how these rows are
reconciled (never left to a worker/retry mechanism — purely additive, new
table only, no change to any existing table, event, or queue).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'a2f8c1e6b9d4'
down_revision: Union[str, None] = 'f1a4d7c2b9e3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Reuses the `message_status_enum` type `e6c3a9f1b7d4` already created
    # in this schema (`ConversationMessage.status`) — `postgresql.ENUM(...,
    # create_type=False)` (not the generic `sa.Enum`, which does not
    # reliably suppress the auto-`CREATE TYPE` DDL event when reused this
    # way — confirmed locally, and matches review-service's own
    # `f1a7c4e93d28` migration doing the identical enum-reuse-across-
    # migrations thing) references the existing type by name only, without
    # re-declaring or re-creating it.
    status_enum = postgresql.ENUM(name='message_status_enum', schema='whatsapp', create_type=False)
    op.create_table(
        'whatsapp_unmatched_statuses',
        sa.Column('wa_message_id', sa.String(length=255), nullable=False),
        sa.Column('status', status_enum, nullable=False),
        sa.Column('status_timestamp', sa.DateTime(timezone=True), nullable=False),
        sa.Column('failed_reason', sa.Text(), nullable=True),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'wa_message_id', 'status', name='uq_whatsapp_unmatched_statuses_message_status'
        ),
        schema='whatsapp',
    )
    op.create_index(
        op.f('ix_whatsapp_whatsapp_unmatched_statuses_wa_message_id'),
        'whatsapp_unmatched_statuses',
        ['wa_message_id'],
        unique=False,
        schema='whatsapp',
    )


def downgrade() -> None:
    op.drop_index(
        op.f('ix_whatsapp_whatsapp_unmatched_statuses_wa_message_id'),
        table_name='whatsapp_unmatched_statuses',
        schema='whatsapp',
    )
    op.drop_table('whatsapp_unmatched_statuses', schema='whatsapp')
    # Does NOT drop `message_status_enum` — it's owned by (and still used
    # by) `conversation_messages.status`, created in an earlier migration;
    # dropping it here would break that column.
