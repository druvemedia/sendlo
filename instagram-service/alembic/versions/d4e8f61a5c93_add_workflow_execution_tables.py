"""add workflow execution tables

Revision ID: d4e8f61a5c93
Revises: 7b1e5f4a92c6
Create Date: 2026-07-31 00:00:00.000000

Workflow Engine Phase A, Milestone 1: schema only, no business logic yet.
instagram-service owns workflow *execution*: `workflow_versions` (a
durable, materialized replica of automation-service's published workflow
definitions — populated later by consuming `WorkflowPublishedEvent`),
`workflow_executions` (one per matched, workflow-enabled automation,
analogous to `message_deliveries`), and `workflow_execution_steps` (each
execution's own immutable copy of its steps, with per-step retry state).

Coexists with `message_deliveries` — the legacy single-step path is
untouched; nothing here changes existing automation behavior.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


# revision identifiers, used by Alembic.
revision: str = 'd4e8f61a5c93'
down_revision: Union[str, None] = '7b1e5f4a92c6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # `op.create_table()` auto-creates any enum type referenced inline via
    # `sa.Enum(...)` as part of creating the table (unlike `op.add_column()`,
    # which does not — see automation-service's 77d3803362ba) — no separate
    # `CREATE TYPE` needed here; adding one manually duplicates the type
    # creation and fails the whole migration.
    op.create_table(
        'workflow_versions',
        sa.Column('workflow_id', sa.UUID(), nullable=False),
        sa.Column('automation_id', sa.UUID(), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('steps', JSONB(), nullable=False),
        sa.Column('content_hash', sa.String(length=64), nullable=False),
        sa.Column('published_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('workflow_id', name='uq_workflow_versions_workflow_id'),
        sa.UniqueConstraint(
            'automation_id', 'version', name='uq_workflow_versions_automation_version'
        ),
        schema='instagram',
    )
    op.create_index(
        op.f('ix_instagram_workflow_versions_automation_id'), 'workflow_versions', ['automation_id'],
        unique=False, schema='instagram',
    )

    op.create_table(
        'workflow_executions',
        sa.Column('event_id', sa.String(length=64), nullable=False),
        sa.Column('automation_id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('instagram_account_id', sa.UUID(), nullable=False),
        sa.Column('workflow_id', sa.UUID(), nullable=False),
        sa.Column('workflow_version', sa.Integer(), nullable=False),
        sa.Column('recipient_id', sa.String(length=255), nullable=False),
        sa.Column('comment_id', sa.String(length=255), nullable=False),
        sa.Column('comment_created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('matched_keyword', sa.String(length=255), nullable=False),
        sa.Column('commenter_username', sa.String(length=255), nullable=True),
        sa.Column('comment_text', sa.Text(), nullable=True),
        sa.Column('current_step_order', sa.Integer(), server_default='0', nullable=True),
        sa.Column(
            'status',
            sa.Enum(
                'PENDING', 'IN_PROGRESS', 'COMPLETED', 'FAILED',
                name='workflow_execution_status_enum', schema='instagram',
            ),
            server_default='PENDING',
            nullable=False,
        ),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('event_id', name='uq_workflow_executions_event_id'),
        schema='instagram',
    )
    op.create_index(
        op.f('ix_instagram_workflow_executions_automation_id'), 'workflow_executions', ['automation_id'],
        unique=False, schema='instagram',
    )
    op.create_index(
        op.f('ix_instagram_workflow_executions_user_id'), 'workflow_executions', ['user_id'],
        unique=False, schema='instagram',
    )
    op.create_index(
        op.f('ix_instagram_workflow_executions_instagram_account_id'), 'workflow_executions',
        ['instagram_account_id'], unique=False, schema='instagram',
    )
    op.create_index(
        op.f('ix_instagram_workflow_executions_workflow_id'), 'workflow_executions', ['workflow_id'],
        unique=False, schema='instagram',
    )

    op.create_table(
        'workflow_execution_steps',
        sa.Column('workflow_execution_id', sa.UUID(), nullable=False),
        sa.Column('step_order', sa.Integer(), nullable=False),
        sa.Column(
            'step_type', sa.Enum('SEND_DM', name='step_type_enum', schema='instagram'), nullable=False
        ),
        sa.Column('config', JSONB(), nullable=False),
        sa.Column(
            'status',
            sa.Enum(
                'PENDING', 'IN_PROGRESS', 'COMPLETED', 'FAILED',
                name='workflow_execution_status_enum', schema='instagram',
            ),
            server_default='PENDING',
            nullable=False,
        ),
        sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('next_retry_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('duration_ms', sa.Integer(), nullable=True),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['workflow_execution_id'], ['instagram.workflow_executions.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'workflow_execution_id', 'step_order', name='uq_execution_steps_execution_order'
        ),
        schema='instagram',
    )
    op.create_index(
        op.f('ix_instagram_workflow_execution_steps_workflow_execution_id'), 'workflow_execution_steps',
        ['workflow_execution_id'], unique=False, schema='instagram',
    )


def downgrade() -> None:
    op.drop_index(
        op.f('ix_instagram_workflow_execution_steps_workflow_execution_id'),
        table_name='workflow_execution_steps', schema='instagram',
    )
    op.drop_table('workflow_execution_steps', schema='instagram')

    op.drop_index(
        op.f('ix_instagram_workflow_executions_workflow_id'), table_name='workflow_executions',
        schema='instagram',
    )
    op.drop_index(
        op.f('ix_instagram_workflow_executions_instagram_account_id'), table_name='workflow_executions',
        schema='instagram',
    )
    op.drop_index(
        op.f('ix_instagram_workflow_executions_user_id'), table_name='workflow_executions', schema='instagram',
    )
    op.drop_index(
        op.f('ix_instagram_workflow_executions_automation_id'), table_name='workflow_executions',
        schema='instagram',
    )
    op.drop_table('workflow_executions', schema='instagram')

    op.drop_index(
        op.f('ix_instagram_workflow_versions_automation_id'), table_name='workflow_versions',
        schema='instagram',
    )
    op.drop_table('workflow_versions', schema='instagram')

    sa.Enum(name='workflow_execution_status_enum', schema='instagram').drop(op.get_bind(), checkfirst=True)
    sa.Enum(name='step_type_enum', schema='instagram').drop(op.get_bind(), checkfirst=True)
