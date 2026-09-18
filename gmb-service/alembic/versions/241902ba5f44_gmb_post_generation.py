"""gmb_post_generation

Revision ID: 241902ba5f44
Revises: 68486c53f60e
Create Date: 2026-09-19 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '241902ba5f44'
down_revision: Union[str, None] = '68486c53f60e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = 'gmb'


def upgrade() -> None:
    # AI-COMMON-4: one independently generated post draft per row — no
    # is_current/attempt-number concept (see the model's module docstring;
    # unlike gmb_reply_generation_attempts, a post has no pre-existing
    # domain object to attach attempts to).
    #
    # Enums created via raw SQL + referenced with create_type=False in the
    # table below — same pattern as gmb_reply_generation's 68486c53f60e
    # migration (a manual `sa.Enum(...).create(checkfirst=True)` call
    # combined with reusing that object as a create_table column type
    # double-emits CREATE TYPE and fails with DuplicateObjectError on a
    # fresh database — verified during AI-COMMON-3).
    op.execute(f"CREATE TYPE {SCHEMA}.gmb_post_type_enum AS ENUM ('UPDATE', 'OFFER', 'EVENT')")
    op.execute(
        f"CREATE TYPE {SCHEMA}.gmb_post_generation_status_enum AS ENUM ('SUCCEEDED', 'FAILED')"
    )
    post_type_enum = postgresql.ENUM(name='gmb_post_type_enum', schema=SCHEMA, create_type=False)
    status_enum = postgresql.ENUM(
        name='gmb_post_generation_status_enum', schema=SCHEMA, create_type=False
    )

    op.create_table(
        'gmb_post_generation_attempts',
        sa.Column('gmb_location_id', sa.UUID(), nullable=False),
        sa.Column('post_type', post_type_enum, nullable=False),
        sa.Column('status', status_enum, nullable=False),
        sa.Column('error_kind', sa.String(length=32), nullable=True),
        sa.Column('title', sa.Text(), nullable=True),
        sa.Column('body', sa.Text(), nullable=True),
        sa.Column('body_char_count', sa.Integer(), nullable=True),
        sa.Column('cta_text', sa.String(length=255), nullable=True),
        sa.Column('provider', sa.String(length=64), nullable=True),
        sa.Column('model', sa.String(length=128), nullable=True),
        sa.Column('prompt_tokens', sa.Integer(), nullable=True),
        sa.Column('completion_tokens', sa.Integer(), nullable=True),
        sa.Column('input_hash', sa.String(length=64), nullable=True),
        sa.Column('input_snapshot', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('succeeded_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('failed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id']),
        sa.PrimaryKeyConstraint('id'),
        schema=SCHEMA,
    )
    op.create_index(
        op.f('ix_gmb_gmb_post_generation_attempts_gmb_location_id'),
        'gmb_post_generation_attempts', ['gmb_location_id'], unique=False, schema=SCHEMA,
    )
    op.create_index(
        'ix_gmb_gmb_post_generation_attempts_location_created', 'gmb_post_generation_attempts',
        ['gmb_location_id', 'created_at'], unique=False, schema=SCHEMA,
    )


def downgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM {SCHEMA}.gmb_post_generation_attempts) THEN
            RAISE EXCEPTION 'Cannot downgrade gmb_post_generation: {SCHEMA}.gmb_post_generation_attempts has rows (generated post content). Archive them first.';
          END IF;
        END $$;
        """
    )
    op.drop_index(
        'ix_gmb_gmb_post_generation_attempts_location_created',
        table_name='gmb_post_generation_attempts', schema=SCHEMA,
    )
    op.drop_index(
        op.f('ix_gmb_gmb_post_generation_attempts_gmb_location_id'),
        table_name='gmb_post_generation_attempts', schema=SCHEMA,
    )
    op.drop_table('gmb_post_generation_attempts', schema=SCHEMA)
    op.execute(f'DROP TYPE IF EXISTS {SCHEMA}.gmb_post_generation_status_enum')
    op.execute(f'DROP TYPE IF EXISTS {SCHEMA}.gmb_post_type_enum')
