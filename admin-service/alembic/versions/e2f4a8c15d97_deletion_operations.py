"""deletion operations

Revision ID: e2f4a8c15d97
Revises: c7d4b91a2e63
Create Date: 2026-08-17 00:00:03.000000

Super Admin Control Plane project (Part C1/H5): tracking tables for
admin-service's cross-service hard-delete sagas. A hard delete touches
multiple owning services with no distributed transaction across them — the
API returns `202 Accepted` + an `operation_id` immediately, and these two
tables are the durable, queryable record of what actually happened, service
by service, including partial failure and per-step retry. See
`app/models/deletion_operation.py` for the full design rationale.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'e2f4a8c15d97'
down_revision: Union[str, None] = 'c7d4b91a2e63'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'deletion_operations',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('type', sa.String(length=50), nullable=False),
        sa.Column('target_id', sa.String(length=255), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False, server_default='IN_PROGRESS'),
        sa.Column('initiated_by_admin_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('action_id', sa.String(length=64), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['initiated_by_admin_id'], ['admin.admin_users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        schema='admin',
    )
    op.create_index('ix_deletion_operations_target_id', 'deletion_operations', ['target_id'], schema='admin')

    op.create_table(
        'deletion_operation_steps',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('operation_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('service', sa.String(length=50), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False, server_default='PENDING'),
        sa.Column('attempted_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('result', postgresql.JSONB(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['operation_id'], ['admin.deletion_operations.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        schema='admin',
    )
    op.create_index(
        'ix_deletion_operation_steps_operation_id', 'deletion_operation_steps', ['operation_id'], schema='admin'
    )


def downgrade() -> None:
    op.drop_table('deletion_operation_steps', schema='admin')
    op.drop_table('deletion_operations', schema='admin')
