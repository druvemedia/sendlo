"""account deletion notifications + progress (Sendlo V1.1.4)

Revision ID: e3a9c5b1d7f2
Revises: d1f4a7c9e2b6
Create Date: 2026-11-06 00:00:00.000000

Additive only:
- `auth.account_deletion_notifications` — durable notification outbox. One
  row per (request, event), UNIQUE, inserted in the same transaction as the
  lifecycle transition that caused it (so a transition that lost a race
  never produces a notification, and retries never duplicate one). Sent by
  a claim/lease dispatcher with bounded retry; never contains message text
  or contact data (rendered at send time from the request row).
- `auth.account_deletion_requests.progress` / `progress_updated_at` —
  nullable, PII-free per-category cleanup summary pushed by the deletion
  worker, so status views can say what is deleted / retained / blocked.

Downgrade drops both; it discards unsent notification state.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = 'e3a9c5b1d7f2'
down_revision: Union[str, None] = 'd1f4a7c9e2b6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'account_deletion_requests', sa.Column('progress', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        schema='auth',
    )
    op.add_column(
        'account_deletion_requests', sa.Column('progress_updated_at', sa.DateTime(timezone=True), nullable=True),
        schema='auth',
    )
    op.create_table(
        'account_deletion_notifications',
        sa.Column('request_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('event', sa.String(length=20), nullable=False),
        sa.Column('status', sa.String(length=10), server_default='PENDING', nullable=False),
        sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('claim_token', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('claimed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_error_code', sa.String(length=50), nullable=True),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(
            "event IN ('SUBMITTED','APPROVED','REJECTED','CANCELLED','DELETING','COMPLETED')",
            name='ck_account_deletion_notifications_event',
        ),
        sa.CheckConstraint(
            "status IN ('PENDING','SENT','FAILED','DEAD','SKIPPED')", name='ck_account_deletion_notifications_status'
        ),
        sa.ForeignKeyConstraint(['request_id'], ['auth.account_deletion_requests.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('request_id', 'event', name='uq_account_deletion_notifications_request_event'),
        schema='auth',
    )
    op.create_index(
        'ix_account_deletion_notifications_status_next_attempt_at',
        'account_deletion_notifications', ['status', 'next_attempt_at'], unique=False, schema='auth',
    )


def downgrade() -> None:
    op.drop_index(
        'ix_account_deletion_notifications_status_next_attempt_at',
        table_name='account_deletion_notifications', schema='auth',
    )
    op.drop_table('account_deletion_notifications', schema='auth')
    op.drop_column('account_deletion_requests', 'progress_updated_at', schema='auth')
    op.drop_column('account_deletion_requests', 'progress', schema='auth')
