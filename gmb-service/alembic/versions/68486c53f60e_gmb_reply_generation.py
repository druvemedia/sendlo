"""gmb_reply_generation

Revision ID: 68486c53f60e
Revises: f2dabaa20990
Create Date: 2026-09-18 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '68486c53f60e'
down_revision: Union[str, None] = 'f2dabaa20990'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = 'gmb'


def upgrade() -> None:
    # AI-COMMON-3: one immutable row per AI reply-generation attempt for
    # one gmb_review. CASCADE on gmb_review_id — see the model's module
    # docstring for why (Google Business Profile content-retention policy).
    #
    # Enum created via raw SQL + referenced with create_type=False in the
    # table below (mirrors review-service's f1a7c4e93d28 RC-4 migration) —
    # NOT `sa.Enum(...).create(op.get_bind(), checkfirst=True)` followed by
    # reusing that same Enum object as a create_table column type, which
    # double-emits CREATE TYPE (once from the explicit .create() call, once
    # implicitly from create_table's own DDL compilation) and fails with
    # DuplicateObjectError on a fresh database.
    op.execute(
        f"CREATE TYPE {SCHEMA}.gmb_reply_generation_status_enum AS ENUM ('SUCCEEDED', 'FAILED')"
    )
    status_enum = postgresql.ENUM(
        name='gmb_reply_generation_status_enum', schema=SCHEMA, create_type=False
    )

    op.create_table(
        'gmb_reply_generation_attempts',
        sa.Column('gmb_review_id', sa.UUID(), nullable=False),
        sa.Column('gmb_location_id', sa.UUID(), nullable=False),
        sa.Column('attempt', sa.Integer(), nullable=False),
        sa.Column('status', status_enum, nullable=False),
        sa.Column('error_kind', sa.String(length=32), nullable=True),
        sa.Column('is_current', sa.Boolean(), server_default='false', nullable=False),
        sa.Column('generated_text', sa.Text(), nullable=True),
        sa.Column('generated_text_char_count', sa.Integer(), nullable=True),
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
        sa.ForeignKeyConstraint(['gmb_review_id'], ['gmb.gmb_reviews.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id']),
        sa.PrimaryKeyConstraint('id'),
        schema=SCHEMA,
    )
    op.create_index(
        op.f('ix_gmb_gmb_reply_generation_attempts_gmb_review_id'),
        'gmb_reply_generation_attempts', ['gmb_review_id'], unique=False, schema=SCHEMA,
    )
    op.create_index(
        'uq_gmb_reply_generation_attempts_review_attempt', 'gmb_reply_generation_attempts',
        ['gmb_review_id', 'attempt'], unique=True, schema=SCHEMA,
    )
    op.create_index(
        'uq_gmb_reply_generation_attempts_current', 'gmb_reply_generation_attempts',
        ['gmb_review_id'], unique=True, schema=SCHEMA,
        postgresql_where=sa.text('is_current'),
    )


def downgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM {SCHEMA}.gmb_reply_generation_attempts) THEN
            RAISE EXCEPTION 'Cannot downgrade gmb_reply_generation: {SCHEMA}.gmb_reply_generation_attempts has rows (generated reply text). Archive them first.';
          END IF;
        END $$;
        """
    )
    op.drop_index(
        'uq_gmb_reply_generation_attempts_current', table_name='gmb_reply_generation_attempts', schema=SCHEMA,
    )
    op.drop_index(
        'uq_gmb_reply_generation_attempts_review_attempt', table_name='gmb_reply_generation_attempts', schema=SCHEMA,
    )
    op.drop_index(
        op.f('ix_gmb_gmb_reply_generation_attempts_gmb_review_id'),
        table_name='gmb_reply_generation_attempts', schema=SCHEMA,
    )
    op.drop_table('gmb_reply_generation_attempts', schema=SCHEMA)
    op.execute(f'DROP TYPE IF EXISTS {SCHEMA}.gmb_reply_generation_status_enum')
