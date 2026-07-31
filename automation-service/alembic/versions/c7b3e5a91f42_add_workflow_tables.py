"""add workflow tables

Revision ID: c7b3e5a91f42
Revises: a1f9d3c2e8b4
Create Date: 2026-07-31 00:00:00.000000

Workflow Engine Phase A, Milestone 1: schema only, no business logic yet.
automation-service owns workflow *definitions* — `workflows` (one row per
published version, 1:many from `automation_id`) and `workflow_steps`
(immutable per version). `automations` gains `workflow_id`/`workflow_version`,
both NULL until a workflow is attached — existing automations are
completely unaffected (see `AutomationMatchedEvent`'s additive fields).

instagram-service owns workflow *execution* (`workflow_versions` — a
materialized, immutable replica populated via `WorkflowPublishedEvent` —
`workflow_executions`, `workflow_execution_steps`); those live in a
separate migration in that service's own schema.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


# revision identifiers, used by Alembic.
revision: str = 'c7b3e5a91f42'
down_revision: Union[str, None] = 'a1f9d3c2e8b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Unlike `op.add_column()` (see the manual `CREATE TYPE` + `add_column`
    # pattern in 77d3803362ba), `op.create_table()` auto-creates any enum
    # type referenced inline via `sa.Enum(...)` as part of creating the
    # table — both `workflow_status_enum` and `step_type_enum` below need
    # no separate `CREATE TYPE` statement; adding one manually here
    # duplicates the type creation and fails the whole migration.
    op.create_table(
        'workflows',
        sa.Column('automation_id', sa.UUID(), nullable=False),
        sa.Column('version', sa.Integer(), server_default='1', nullable=False),
        sa.Column(
            'status',
            sa.Enum('ACTIVE', 'ARCHIVED', name='workflow_status_enum', schema='automation'),
            server_default='ACTIVE',
            nullable=False,
        ),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['automation_id'], ['automation.automations.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('automation_id', 'version', name='uq_workflows_automation_version'),
        schema='automation',
    )
    op.create_index(
        op.f('ix_automation_workflows_automation_id'), 'workflows', ['automation_id'],
        unique=False, schema='automation',
    )
    op.create_index(
        'ux_workflows_automation_active', 'workflows', ['automation_id'],
        unique=True, schema='automation', postgresql_where=sa.text("status = 'ACTIVE'"),
    )

    op.create_table(
        'workflow_steps',
        sa.Column('workflow_id', sa.UUID(), nullable=False),
        sa.Column('step_order', sa.Integer(), nullable=False),
        sa.Column(
            'step_type', sa.Enum('SEND_DM', name='step_type_enum', schema='automation'), nullable=False
        ),
        sa.Column('is_active', sa.Boolean(), server_default='true', nullable=False),
        sa.Column('config', JSONB(), server_default='{}', nullable=False),
        sa.Column('condition', JSONB(), nullable=True),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['workflow_id'], ['automation.workflows.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('workflow_id', 'step_order', name='uq_workflow_steps_workflow_order'),
        schema='automation',
    )
    op.create_index(
        op.f('ix_automation_workflow_steps_workflow_id'), 'workflow_steps', ['workflow_id'],
        unique=False, schema='automation',
    )

    op.add_column('automations', sa.Column('workflow_id', sa.UUID(), nullable=True), schema='automation')
    op.add_column(
        'automations', sa.Column('workflow_version', sa.Integer(), nullable=True), schema='automation'
    )
    op.create_foreign_key(
        'fk_automations_workflow_id', 'automations', 'workflows',
        ['workflow_id'], ['id'], source_schema='automation', referent_schema='automation',
    )


def downgrade() -> None:
    op.drop_constraint('fk_automations_workflow_id', 'automations', schema='automation', type_='foreignkey')
    op.drop_column('automations', 'workflow_version', schema='automation')
    op.drop_column('automations', 'workflow_id', schema='automation')

    op.drop_index(
        op.f('ix_automation_workflow_steps_workflow_id'), table_name='workflow_steps', schema='automation',
    )
    op.drop_table('workflow_steps', schema='automation')

    op.drop_index('ux_workflows_automation_active', table_name='workflows', schema='automation')
    op.drop_index(op.f('ix_automation_workflows_automation_id'), table_name='workflows', schema='automation')
    op.drop_table('workflows', schema='automation')

    sa.Enum(name='step_type_enum', schema='automation').drop(op.get_bind(), checkfirst=True)
    sa.Enum(name='workflow_status_enum', schema='automation').drop(op.get_bind(), checkfirst=True)
