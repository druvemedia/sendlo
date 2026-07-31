"""add message_templates table

Revision ID: 4f8a2c19e6b7
Revises: 77d3803362ba
Create Date: 2026-07-31 00:00:00.000000

Foundation Sprint, Feature 3: reusable message templates — edit one
template, every automation that references it updates. Standalone table;
`automations.template_id` (future workflow-engine work) isn't added here.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


# revision identifiers, used by Alembic.
revision: str = '4f8a2c19e6b7'
down_revision: Union[str, None] = '77d3803362ba'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'message_templates',
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column(
            'type',
            sa.Enum('DM', 'PUBLIC_REPLY', 'GENERIC', name='message_template_type_enum', schema='automation'),
            server_default='GENERIC',
            nullable=False,
        ),
        sa.Column('content', sa.Text(), nullable=False),
        sa.Column('variables', JSONB(), server_default='[]', nullable=False),
        sa.Column('deleted_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('version', sa.Integer(), server_default='1', nullable=False),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        schema='automation',
    )
    op.create_index(
        'ix_message_templates_user_id_deleted_at', 'message_templates',
        ['user_id', 'deleted_at'], unique=False, schema='automation',
    )
    op.create_index(
        op.f('ix_automation_message_templates_user_id'), 'message_templates', ['user_id'],
        unique=False, schema='automation',
    )


def downgrade() -> None:
    op.drop_index(
        op.f('ix_automation_message_templates_user_id'), table_name='message_templates', schema='automation',
    )
    op.drop_index('ix_message_templates_user_id_deleted_at', table_name='message_templates', schema='automation')
    op.drop_table('message_templates', schema='automation')
    sa.Enum(name='message_template_type_enum', schema='automation').drop(op.get_bind(), checkfirst=True)
