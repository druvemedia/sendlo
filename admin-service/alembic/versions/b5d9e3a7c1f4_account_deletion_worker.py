"""account deletion worker (Sendlo V1.1.2)

Revision ID: b5d9e3a7c1f4
Revises: f8c2d6a1b4e9
Create Date: 2026-11-05 00:00:02.000000

Additive only (docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md §4.6, §5.4):

`admin.deletion_operations` — every new column is nullable, so every
existing `USER_HARD_DELETE` row is untouched and the manual saga keeps its
exact behaviour:
  - `deletion_request_id` (unique) links a worker-driven
    `ACCOUNT_DELETION_REQUEST` operation to its auth-service request; the
    unique index is what makes "one operation per request" true under
    concurrent workers (INSERT ... ON CONFLICT DO NOTHING).
  - `claim_token` / `claimed_at` / `claimed_by` — the worker lease. A
    claim older than the lease TTL (by the DB clock) can be taken over
    under a NEW token; every later write is fenced on the token.
  - `request_completed_at` — set only after auth-service has confirmed the
    request's DELETING → COMPLETED transition.

`admin.deletion_operation_steps`:
  - `attempts` (NOT NULL, default 0 — existing rows get 0),
    `next_attempt_at` (DB-clock backoff), `error_code` (classification,
    no message text).

`admin.worker_heartbeats` — new table, one row per worker instance, so the
operational health endpoint can tell whether the worker is alive.

Downgrade drops the new table/columns; lossless while no
ACCOUNT_DELETION_REQUEST operation exists. Once one does, downgrading
discards its lease/retry state and link — do not downgrade while account
deletion operations are in flight.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = 'b5d9e3a7c1f4'
down_revision: Union[str, None] = 'f8c2d6a1b4e9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('deletion_operations', sa.Column('deletion_request_id', sa.String(length=64), nullable=True), schema='admin')
    op.add_column('deletion_operations', sa.Column('claim_token', postgresql.UUID(as_uuid=True), nullable=True), schema='admin')
    op.add_column('deletion_operations', sa.Column('claimed_at', sa.DateTime(timezone=True), nullable=True), schema='admin')
    op.add_column('deletion_operations', sa.Column('claimed_by', sa.String(length=100), nullable=True), schema='admin')
    op.add_column(
        'deletion_operations', sa.Column('request_completed_at', sa.DateTime(timezone=True), nullable=True), schema='admin'
    )
    op.create_index(
        'uq_deletion_operations_deletion_request_id', 'deletion_operations', ['deletion_request_id'],
        unique=True, schema='admin',
    )

    op.add_column(
        'deletion_operation_steps',
        sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
        schema='admin',
    )
    op.add_column(
        'deletion_operation_steps', sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=True), schema='admin'
    )
    op.add_column('deletion_operation_steps', sa.Column('error_code', sa.String(length=50), nullable=True), schema='admin')

    op.create_table(
        'worker_heartbeats',
        sa.Column('instance_id', sa.String(length=100), nullable=False),
        sa.Column('worker_name', sa.String(length=100), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('last_beat_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('last_pass_completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_pass_error_code', sa.String(length=50), nullable=True),
        sa.Column('stopped_at', sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint('instance_id'),
        schema='admin',
    )
    op.create_index(
        'ix_worker_heartbeats_worker_name_last_beat_at', 'worker_heartbeats', ['worker_name', 'last_beat_at'],
        unique=False, schema='admin',
    )


def downgrade() -> None:
    op.drop_index('ix_worker_heartbeats_worker_name_last_beat_at', table_name='worker_heartbeats', schema='admin')
    op.drop_table('worker_heartbeats', schema='admin')
    op.drop_column('deletion_operation_steps', 'error_code', schema='admin')
    op.drop_column('deletion_operation_steps', 'next_attempt_at', schema='admin')
    op.drop_column('deletion_operation_steps', 'attempts', schema='admin')
    op.drop_index('uq_deletion_operations_deletion_request_id', table_name='deletion_operations', schema='admin')
    op.drop_column('deletion_operations', 'request_completed_at', schema='admin')
    op.drop_column('deletion_operations', 'claimed_by', schema='admin')
    op.drop_column('deletion_operations', 'claimed_at', schema='admin')
    op.drop_column('deletion_operations', 'claim_token', schema='admin')
    op.drop_column('deletion_operations', 'deletion_request_id', schema='admin')
