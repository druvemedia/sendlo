"""account deletion requests (Sendlo V1.1.1)

Revision ID: d1f4a7c9e2b6
Revises: 7527306e842a
Create Date: 2026-11-05 00:00:00.000000

Additive only (docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md §5.2):

- `auth.users.deletion_requested_at` — new nullable column, NULL for every
  existing row, so no existing account changes behaviour. Login/refresh
  only reject when it is non-NULL, which nothing can set while
  `ACCOUNT_DELETION_ENABLED` is off.
- `auth.account_deletion_requests` — new table. CHECK constraints make the
  7-day cancellation window and 14-day review deadline database
  invariants; a partial unique index allows one open request per user.
- `auth.account_deletion_request_events` — new append-only transition log.

Downgrade drops the two tables and the column. Lossless only while no
deletion request has ever been created in that environment (the flag has
never been on). Once requests exist, downgrading discards the deletion
receipts and audit trail and silently lifts every pending restriction —
do not downgrade with open requests; process or export them first.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'd1f4a7c9e2b6'
down_revision: Union[str, None] = '7527306e842a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_STATUSES = "'PENDING','APPROVED','DELETING','COMPLETED','CANCELLED','REJECTED'"
_OPEN_STATUSES = "'PENDING','APPROVED','DELETING'"


def upgrade() -> None:
    op.add_column(
        'users', sa.Column('deletion_requested_at', sa.DateTime(timezone=True), nullable=True), schema='auth'
    )

    op.create_table(
        'account_deletion_requests',
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('channel', sa.String(length=10), nullable=False),
        sa.Column('requested_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('cancel_until', sa.DateTime(timezone=True), nullable=False),
        sa.Column('deadline_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('approved_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('rejected_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('cancelled_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('deletion_started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('decided_by_admin_id', sa.String(length=64), nullable=True),
        sa.Column('decided_by_system', sa.Boolean(), server_default='false', nullable=False),
        sa.Column('rejection_reason_code', sa.String(length=50), nullable=True),
        sa.Column('rejection_note', sa.Text(), nullable=True),
        sa.Column('user_reason', sa.Text(), nullable=True),
        sa.Column('notify_email', sa.Text(), nullable=True),
        sa.Column('notify_phone', sa.Text(), nullable=True),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(f"status IN ({_STATUSES})", name='ck_account_deletion_requests_status'),
        sa.CheckConstraint("channel IN ('APP','WEB')", name='ck_account_deletion_requests_channel'),
        sa.CheckConstraint(
            "cancel_until = requested_at + interval '7 days'", name='ck_account_deletion_requests_cancel_window'
        ),
        sa.CheckConstraint(
            "deadline_at = requested_at + interval '14 days'", name='ck_account_deletion_requests_review_deadline'
        ),
        sa.ForeignKeyConstraint(['user_id'], ['auth.users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        schema='auth',
    )
    op.create_index(
        op.f('ix_auth_account_deletion_requests_user_id'),
        'account_deletion_requests', ['user_id'], unique=False, schema='auth',
    )
    op.create_index(
        'uq_account_deletion_requests_open_per_user',
        'account_deletion_requests', ['user_id'], unique=True, schema='auth',
        postgresql_where=sa.text(f"status IN ({_OPEN_STATUSES})"),
    )
    op.create_index(
        'ix_account_deletion_requests_status_deadline_at',
        'account_deletion_requests', ['status', 'deadline_at'], unique=False, schema='auth',
    )
    op.create_index(
        'ix_account_deletion_requests_status_cancel_until',
        'account_deletion_requests', ['status', 'cancel_until'], unique=False, schema='auth',
    )

    op.create_table(
        'account_deletion_request_events',
        sa.Column('sequence', sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column('request_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('from_status', sa.String(length=20), nullable=True),
        sa.Column('to_status', sa.String(length=20), nullable=False),
        sa.Column('actor_type', sa.String(length=10), nullable=False),
        sa.Column('actor_id', sa.String(length=64), nullable=True),
        sa.Column('reason_code', sa.String(length=50), nullable=True),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['request_id'], ['auth.account_deletion_requests.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('sequence'),
        schema='auth',
    )
    op.create_index(
        op.f('ix_auth_account_deletion_request_events_request_id'),
        'account_deletion_request_events', ['request_id'], unique=False, schema='auth',
    )


def downgrade() -> None:
    op.drop_index(
        op.f('ix_auth_account_deletion_request_events_request_id'),
        table_name='account_deletion_request_events', schema='auth',
    )
    op.drop_table('account_deletion_request_events', schema='auth')
    op.drop_index('ix_account_deletion_requests_status_cancel_until', table_name='account_deletion_requests', schema='auth')
    op.drop_index('ix_account_deletion_requests_status_deadline_at', table_name='account_deletion_requests', schema='auth')
    op.drop_index('uq_account_deletion_requests_open_per_user', table_name='account_deletion_requests', schema='auth')
    op.drop_index(
        op.f('ix_auth_account_deletion_requests_user_id'), table_name='account_deletion_requests', schema='auth'
    )
    op.drop_table('account_deletion_requests', schema='auth')
    op.drop_column('users', 'deletion_requested_at', schema='auth')
